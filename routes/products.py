import base64
import contextlib
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from io import BytesIO

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_babel import gettext
from flask_login import current_user, login_required

from extensions import db, limiter
from models import (
    Product,
    ProductImportJob,
    ProductImportJobStatus,
    ProductImportTemplate,
    ProductPartner,
    StockMovement,
)
from services.import_job_service import ImportJobService, ProductImportService
from services.logging_core import LoggingCore
from services.product_service import ProductService
from services.stock_service import StockService
from utils.api_response import error_response, success_response
from utils.branching import (
    ensure_warehouse_access,
    get_accessible_warehouse_ids,
    get_accessible_warehouses,
    get_branch_stock_map,
    should_show_all_branch_columns,
)
from utils.db_safety import atomic_transaction
from utils.decorators import (
    any_permission_required,
    branch_scope_id,
    enforce_resource_limit,
    permission_required,
)
from utils.error_messages import ErrorCategory, ErrorMessages, refuse, safe_error
from utils.gl_reference_types import GLRef
from utils.helpers import generate_barcode, generate_sku, save_uploaded_file
from utils.numeric_input import parse_decimal_field
from utils.static_asset_paths import tenant_upload_dir
from utils.tenanting import (
    assign_tenant_id,
    get_active_tenant_id,
    tenant_get_or_404,
)

products_bp = Blueprint("products", __name__, url_prefix="/products")


def _tenant_business_type_default():
    tid = get_active_tenant_id(current_user)
    if not tid:
        return "general"
    return ProductService.tenant_business_type(tid) or "general"


def _tenant_category_or_404(category_id):
    tid = get_active_tenant_id(current_user)
    if not tid:
        abort(404)
    category = ProductService.get_active_category(category_id, tid)
    if not category:
        abort(404)
    return category


def _category_payload(data):
    if not data:
        return None, None, None, gettext("بيانات غير صحيحة")
    name = (data.get("name") or "").strip()
    name_ar = (data.get("name_ar") or "").strip() or None
    description = (data.get("description") or "").strip() or None
    if not name:
        return None, None, None, gettext("⚠️ يجب إدخال اسم الفئة.")
    return name, name_ar, description, None


def _category_name_taken(tenant_id, name, exclude_id=None):
    return ProductService.category_name_taken(tenant_id, name, exclude_id=exclude_id)


def _category_json(category):
    product_count = ProductService.count_products_in_category(category.tenant_id, category.id)
    return {
        "id": category.id,
        "name": category.name,
        "name_ar": category.name_ar,
        "description": category.description,
        "product_count": product_count,
    }


def _category_name_conflict(tenant_id, name, exclude_id=None):
    return ProductService.find_category_name_conflict(tenant_id, name, exclude_id=exclude_id)


def _category_to_json(category):
    return {
        "id": category.id,
        "name": category.name,
        "name_ar": category.name_ar,
        "description": category.description,
    }


def _parse_category_payload(data):
    if not data:
        return None, None, None, gettext("بيانات غير صحيحة")
    name = (data.get("name") or "").strip()
    name_ar = (data.get("name_ar") or "").strip() or None
    description = (data.get("description") or "").strip() or None
    if not name:
        return None, None, None, gettext("⚠️ يجب إدخال اسم الفئة.")
    return name, name_ar, description, None


def _validate_product_create_payload(form, *, warehouse_id, initial_stock, cost_price):
    """Server-side rules aligned with the create form legend."""
    errors = []
    if not (request.form.get("name") or "").strip():
        errors.append(gettext("يرجى إدخال اسم المنتج باللغة الإنجليزية."))
    if form.regular_price.data is None:
        errors.append(gettext("يرجى تحديد سعر البيع للمنتج."))
    elif form.regular_price.data < 0:
        errors.append(gettext("سعر البيع يجب أن يكون صفراً أو أكثر."))
    if not warehouse_id:
        errors.append(gettext("يرجى اختيار المستودع الذي سيتم تخزين المنتج فيه."))
    if initial_stock < 0:
        errors.append(gettext("المخزون الافتتاحي لا يمكن أن يكون سالباً."))
    has_positive_stock = initial_stock > 0
    missing_cost = cost_price <= 0
    if has_positive_stock and missing_cost:
        errors.append(gettext("عند إدخال مخزون افتتاحي، يجب تحديد سعر التكلفة (أكبر من صفر) لإتمام التسجيل المحاسبي."))
    return errors


def _ensure_product_scope(product):
    """Tenant isolation is enforced by tenant_get_or_404 on CRUD routes.

    Branch stock visibility (get_visible_products_query) applies to listings,
    POS, and warehouse pickers — not to product master view/edit/delete.
    """
    return product


def safe_float(value, default=0.0):
    """Parse a float from form data — returns *default* on empty/invalid input."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return default
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


def _dec(value, field: str, default=Decimal("0")):
    """Parse a money field strictly.

    Empty -> *default* (the field was not supplied). Anything that is not a
    number -> ValueError naming the field, so the operator is told instead of
    the product silently storing a zero price.
    """
    return parse_decimal_field(value, default=default, field=field)


def require_float(value):
    """Parse a float for API/stock-update endpoints — raises ValueError on
    empty/invalid input so the caller can return a strict 422."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        raise ValueError("Empty or None value")
    try:
        return float(value)
    except (ValueError, TypeError):
        raise ValueError(gettext("قيمة رقمية غير صحيحة"))


def _parse_product_partners(form):
    raw_partner_ids = form.getlist("partner_customer_id[]")
    raw_percentages = form.getlist("partner_percentage[]")
    count = max(len(raw_partner_ids), len(raw_percentages))

    seen_partner_ids = set()
    partners = []
    total = 0.0

    for i in range(count):
        partner_id_raw = (raw_partner_ids[i] if i < len(raw_partner_ids) else "") or ""
        percentage_raw = (raw_percentages[i] if i < len(raw_percentages) else "") or ""

        partner_id_raw = partner_id_raw.strip()
        percentage_raw = percentage_raw.strip()

        if not partner_id_raw and not percentage_raw:
            continue

        if not partner_id_raw or not percentage_raw:
            return None, gettext("⚠️ يرجى اختيار الشريك وإدخال نسبته في كل سطر.")

        try:
            partner_id = int(partner_id_raw)
        except Exception:
            return None, gettext("⚠️ الشريك المحدد غير صالح.")

        try:
            percentage = float(percentage_raw)
        except Exception:
            return None, gettext("⚠️ نسبة الشريك غير صحيحة.")

        if percentage <= 0 or percentage > 100:
            return None, gettext("⚠️ نسبة الشريك يجب أن تكون بين 0 و 100.")

        if partner_id in seen_partner_ids:
            return None, gettext("⚠️ لا يمكن تكرار نفس الشريك أكثر من مرة لنفس المنتج.")

        partner_customer = ProductService.find_scoped_customer(partner_id, "partner", branch_scope_id=branch_scope_id())
        if not partner_customer:
            return None, gettext("⚠️ الشريك المحدد غير موجود أو غير مُعرّف كـ شريك.")

        seen_partner_ids.add(partner_id)
        total += percentage
        partners.append({"partner_customer_id": partner_id, "percentage": percentage})

    if total > 100.000001:
        return None, gettext("⚠️ مجموع نسب الشركاء لا يمكن أن يتجاوز 100%.")

    return partners, None


def _annotate_visible_stock(products):
    warehouse_ids = get_accessible_warehouse_ids(current_user)
    stock_map = {}
    if warehouse_ids:
        stock_map = get_branch_stock_map(
            product_ids=[product.id for product in products],
            warehouse_ids=warehouse_ids,
        )

    for product in products:
        if warehouse_ids:
            product.visible_stock = stock_map.get(product.id, 0)
        else:
            product.visible_stock = product.current_stock or 0
    return products


def _annotate_branch_and_warehouse_info(products, warehouse_ids):
    """
    For all-branches views, annotate each product with visible warehouse names
    and branch names based on accessible stock movements.
    """
    return ProductService.annotate_branch_and_warehouse_info(products, warehouse_ids)


@products_bp.route("/import-template")
@login_required
@permission_required("manage_products")
def download_import_template():
    """Generate and return Excel template for product import."""
    try:
        import pandas as pd

        df = pd.DataFrame(
            columns=[
                gettext("اسم المنتج"),
                gettext("السعر"),
                gettext("التكلفة"),
                gettext("الكمية"),
                "SKU",
                gettext("الباركود"),
                gettext("الوصف"),
                gettext("التصنيف"),
                gettext("مدة الكفالة"),
            ]
        )
        df.loc[0] = ["", 0, 0, 0, "", "", "", "", 0]
        output = BytesIO()
        df.to_excel(output, index=False, engine="openpyxl")
        output.seek(0)
        return send_file(
            output,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name="product_import_template.xlsx",
        )
    except Exception as e:
        current_app.logger.warning("Import template generation failed: %s", e)
        return redirect(url_for("products.import_products"))


def _read_import_dataframe(filepath, ext):
    import pandas as pd

    if ext == ".csv":
        return pd.read_csv(filepath)
    return pd.read_excel(filepath)


@products_bp.route("/import", methods=["GET", "POST"])
@login_required
@permission_required("manage_products")
@enforce_resource_limit("storage")
def import_products():
    import os

    tid = get_active_tenant_id(current_user)

    # GET: Show import page with options
    if request.method == "GET":
        templates = ProductImportTemplate.query.filter_by(tenant_id=tid).all()
        return render_template("products/import.html", templates=ProductImportTemplate.to_dict_list(templates))

    # POST: Handle file upload and start import job
    if "file" not in request.files:
        flash(gettext("لم يتم اختيار ملف، يرجى اختيار ملف الإكسل أو CSV أولاً."), "warning")
        return redirect(request.url)

    file = request.files["file"]
    if file.filename == "":
        flash(gettext("لم يتم اختيار ملف صالح، يرجى اختيار ملف الإكسل أو CSV أولاً."), "warning")
        return redirect(request.url)

    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in (".csv", ".xlsx", ".xls"):
        flash(gettext("نوع الملف غير مدعوم. ندعم فقط ملفات Excel و CSV."), "warning")
        return redirect(request.url)

    file_content = file.read()
    filename = f"import_{uuid.uuid4().hex}{ext}"

    # Get options from form
    job_name = request.form.get("job_name", "").strip() or None
    template_id = request.form.get("template_id")
    template_id = int(template_id) if template_id and template_id.isdigit() else None
    is_dry_run = request.form.get("dry_run") == "on"
    update_existing = request.form.get("update_existing") == "on"
    run_background = (
        request.form.get("background") == "on" and len(file_content) > 10000
    )  # Auto-background for large files

    # Create import job
    job = ImportJobService.create_job(
        tenant_id=tid,
        user_id=current_user.id,
        file_content=file_content,
        filename=file.filename or filename,
        job_name=job_name,
        template_id=template_id,
        is_dry_run=is_dry_run,
    )
    job.update_existing = update_existing

    if run_background:
        # Persist the job before queueing it: the Celery worker reads the job
        # by id in its own session, so the row must be committed first.
        with atomic_transaction("import_job_create"):
            db.session.flush()

        # Queue background job
        file_b64 = base64.b64encode(file_content).decode()
        from services.import_job_service import process_product_import_task

        # The tenant travels with the message: a Celery task has no request
        # context, so the ORM tenant guard is off inside it and the task has
        # to know which tenant's job it is working on.
        task = process_product_import_task.delay(job.id, file_b64, file.filename, update_existing, job.tenant_id)
        with atomic_transaction("import_job_queue"):
            job.celery_task_id = task.id
            db.session.flush()

        flash(gettext("تم بدء الاستيراد في الخلفية. يمكنك متابعة التقدم من صفحة المهام."), "info")
        return redirect(url_for("products.import_jobs"))

    # Synchronous import (for smaller files or dry-run). Commit the job first:
    # the import boundary below rolls the whole session back on failure, so the
    # failure can only be recorded against a job row that survives the rollback.
    with atomic_transaction("import_job_create_sync"):
        db.session.flush()

    try:
        with atomic_transaction("product_import_sync"):
            service = ProductImportService(tid, current_user.id)
            if template_id:
                template = ProductImportTemplate.query.filter_by(id=template_id, tenant_id=tid).first()
                if template:
                    service.set_template(template)

            job.original_filename = file.filename or filename
            job.update_existing = update_existing

            results = service.run_import(
                file_content=file_content,
                filename=file.filename or filename,
                job=job,
                update_existing=update_existing,
            )
    except Exception as e:
        current_app.logger.error("product import failed: %s", e, exc_info=True)
        # The boundary above rolled back every product, stock movement and job
        # progress update from this attempt. Record the failure in a SEPARATE
        # boundary, the same way the Celery task's import_task_fail path does.
        with atomic_transaction("import_sync_fail"):
            try:
                ImportJobService.fail_job(job.id, str(e))
            except Exception as record_error:
                # The job row can be absent (an already-deleted job or a
                # duplicate-detection result). Never let recording the failure
                # mask the user-facing handling of the original error.
                current_app.logger.warning("could not record failure for import job %s: %s", job.id, record_error)
        flash(gettext("حدث خطأ أثناء معالجة الملف: يرجى التأكد من صحة البيانات وإعادة المحاولة."), "danger")
        return redirect(url_for("products.import_products"))

    # Present the outcome only after the boundary committed. A presentation
    # error must not be mistaken for a failed import and roll work back.
    if results.get("dry_run"):
        flash(gettext("معاينة الاستيراد جاهزة. راجع النتائج قبل التنفيذ الفعلي."), "info")
        return render_template("products/import_preview.html", preview=results["preview"], job=job)

    if results["success"] > 0:
        flash(gettext(f"تم استيراد {results['success']} منتج بنجاح."), "success")

    if results["errors"] > 0:
        flash(
            gettext(f"لم يتم استيراد {results['errors']} منتج. يرجى مراجعة البيانات والمحاولة مرة أخرى."),
            "warning",
        )

    return redirect(url_for("products.import_job_detail", job_id=job.id))


@products_bp.route("/import-grid", methods=["POST"])
@login_required
@permission_required("manage_products")
def import_grid():
    names = request.form.getlist("name[]")
    prices = request.form.getlist("price[]")
    costs = request.form.getlist("cost[]")
    stocks = request.form.getlist("stock[]")
    skus = request.form.getlist("sku[]")
    barcodes = request.form.getlist("barcode[]")

    count = 0
    errors = 0
    error_rows: list[int] = []

    tid = get_active_tenant_id(current_user)
    warehouse = ProductService.get_default_warehouse(tid)

    with atomic_transaction("product_grid_import"):
        for i in range(len(names)):
            name = names[i].strip()
            if not name:
                continue

            # One savepoint per row: if the stock/GL work fails after the
            # product was flushed, rolling the savepoint back removes the
            # half-written product instead of committing it with zero stock.
            savepoint = db.session.begin_nested()
            try:
                price = float(prices[i]) if i < len(prices) and prices[i] else 0.0
                cost = float(costs[i]) if i < len(costs) and costs[i] else 0.0
                stock = float(stocks[i]) if i < len(stocks) and stocks[i] else 0.0

                sku = skus[i].strip() if i < len(skus) else ""
                if not sku:
                    sku = generate_sku()

                barcode = barcodes[i].strip() if i < len(barcodes) else ""
                if not barcode:
                    barcode = sku

                new_product = ProductService.create_product(
                    name=name,
                    regular_price=price,
                    cost_price=cost,
                    sku=sku,
                    barcode=barcode,
                    tenant_id=tid,
                )
                db.session.flush()

                if stock > 0:
                    StockService.add_opening_stock(
                        product_id=new_product.id,
                        quantity=stock,
                        notes=gettext("مخزون افتتاحي من إدخال سريع"),
                        warehouse_id=warehouse.id if warehouse else None,
                    )

                savepoint.commit()
                count += 1
            except Exception as e:
                savepoint.rollback()
                errors += 1
                error_rows.append(i + 1)
                current_app.logger.error(
                    "grid import row %s failed: %s (failed rows: %s)", i + 1, e, error_rows, exc_info=True
                )

    if count > 0:
        flash(gettext(f"تم إضافة {count} منتج بنجاح."), "success")
    if errors > 0:
        flash(
            gettext(f"حدث خطأ في {errors} صف أثناء الإضافة. يرجى مراجعة البيانات."),
            "warning",
        )

    return redirect(url_for("products.index"))


@products_bp.route("/")
@login_required
@permission_required("manage_products")
def index():
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)
    search = request.args.get("search", "", type=str)
    category_id = request.args.get("category", type=int)
    stock_filter = request.args.get("stock", "", type=str)

    query = StockService.get_visible_products_query(current_user)

    if search:
        search_filter = f"%{search}%"
        query = query.filter(
            db.or_(
                Product.name.ilike(search_filter),
                Product.sku.ilike(search_filter),
                Product.barcode.ilike(search_filter),
            )
        )

    if category_id:
        query = query.filter_by(category_id=category_id)

    scoped_branch_id = branch_scope_id()
    if scoped_branch_id is not None:
        products = query.order_by(Product.name).all()
        _annotate_visible_stock(products)
        if stock_filter == "low":
            products = [p for p in products if 0 < (p.visible_stock or 0) <= (p.min_stock_alert or 0)]
        elif stock_filter == "out":
            products = [p for p in products if (p.visible_stock or 0) <= 0]
        total = len(products)
        start = (page - 1) * per_page
        end = start + per_page
        page_items = products[start:end]

        class SimplePagination:
            def __init__(self, page, per_page, total):
                self.page = page
                self.per_page = per_page
                self.total = total
                self.pages = (total + per_page - 1) // per_page if total else 0
                self.has_prev = page > 1
                self.has_next = page < self.pages
                self.prev_num = page - 1 if self.has_prev else None
                self.next_num = page + 1 if self.has_next else None

            def iter_pages(self, left_edge=2, left_current=2, right_current=5, right_edge=2):
                """Match Flask-SQLAlchemy's Pagination API used by the shared pager."""
                last = 0
                for num in range(1, self.pages + 1):
                    if (
                        num <= left_edge
                        or (self.page - left_current - 1 < num < self.page + right_current)
                        or num > self.pages - right_edge
                    ):
                        if last + 1 != num:
                            yield None
                        yield num
                        last = num

        pagination = SimplePagination(page, per_page, total)
        items = page_items
    else:
        if stock_filter == "low":
            query = query.filter(Product.current_stock <= Product.min_stock_alert)
        elif stock_filter == "out":
            query = query.filter(Product.current_stock <= 0)
        pagination = query.order_by(Product.name).paginate(page=page, per_page=per_page, error_out=False)
        items = pagination.items
        _annotate_visible_stock(items)

    category_list = ProductService.list_active_categories(get_active_tenant_id(current_user))
    show_branch_columns = should_show_all_branch_columns(current_user)
    warehouse_ids = get_accessible_warehouse_ids(current_user)
    if show_branch_columns:
        _annotate_branch_and_warehouse_info(items, warehouse_ids)

    return render_template(
        "products/index.html",
        products=items,
        pagination=pagination,
        categories=category_list,
        show_branch_columns=show_branch_columns,
        warehouses=get_accessible_warehouses(current_user),
        search=search,
        category_id=category_id,
        stock_filter=stock_filter,
        per_page=per_page,
    )


@products_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("manage_products")
@limiter.limit("10 per minute", methods=["POST"])
@enforce_resource_limit("storage")
def create():
    from forms.product import ProductForm

    form = ProductForm()

    category_list = ProductService.list_active_categories(get_active_tenant_id(current_user))
    form.category_id.choices = [(0, gettext("بلا"))] + [(c.id, c.name) for c in category_list]
    preselected_warehouse_id = request.args.get("warehouse_id", type=int)
    default_industry = _tenant_business_type_default()
    merchants = ProductService.scoped_customers("merchant", branch_scope_id=branch_scope_id())
    partners = ProductService.scoped_customers("partner", branch_scope_id=branch_scope_id())

    if request.method == "POST":
        if form.validate_on_submit():
            try:
                sku = (request.form.get("sku") or "").strip() or generate_sku()

                warehouse_id = request.form.get("warehouse_id", type=int)
                current_stock = _dec(request.form.get("current_stock"), "current_stock")
                initial_stock = current_stock
                cost_price = _dec(request.form.get("cost_price"), "cost_price")

                payload_errors = _validate_product_create_payload(
                    form,
                    warehouse_id=warehouse_id,
                    initial_stock=initial_stock,
                    cost_price=cost_price,
                )
                if payload_errors:
                    for msg in payload_errors:
                        flash(f"⚠️ {msg}", "warning")
                    warehouses = get_accessible_warehouses(current_user)
                    return render_template(
                        "products/create.html",
                        form=form,
                        categories=category_list,
                        warehouses=warehouses,
                        merchants=merchants,
                        partners=partners,
                        preselected_warehouse_id=preselected_warehouse_id,
                        default_industry=default_industry,
                    )

                try:
                    warehouse = ensure_warehouse_access(warehouse_id, user=current_user)
                except ValueError:
                    flash(
                        gettext("المستودع المحدد غير صالح أو غير متاح لك. يرجى اختيار مستودع من القائمة."),
                        "warning",
                    )
                    warehouses = get_accessible_warehouses(current_user)
                    return render_template(
                        "products/create.html",
                        form=form,
                        categories=category_list,
                        warehouses=warehouses,
                        merchants=merchants,
                        partners=partners,
                        preselected_warehouse_id=preselected_warehouse_id,
                        default_industry=default_industry,
                    )

                merchant_customer_id = request.form.get("merchant_customer_id", type=int)
                if merchant_customer_id:
                    merchant_customer = ProductService.find_scoped_customer(
                        merchant_customer_id, "merchant", branch_scope_id=branch_scope_id()
                    )
                    if not merchant_customer:
                        flash(
                            gettext("⚠️ التاجر المحدد غير موجود أو غير مُعرّف كتاجر."),
                            "warning",
                        )
                        warehouses = get_accessible_warehouses(current_user)
                        partners_json = [{"id": p.id, "name": p.name} for p in partners]
                        return render_template(
                            "products/create.html",
                            form=form,
                            categories=category_list,
                            warehouses=warehouses,
                            merchants=merchants,
                            partners=partners,
                            partners_json=partners_json,
                            preselected_warehouse_id=preselected_warehouse_id,
                            default_industry=default_industry,
                        )

                partner_rows, partner_error = _parse_product_partners(request.form)
                if partner_error:
                    flash(partner_error, "warning")
                    warehouses = get_accessible_warehouses(current_user)
                    return render_template(
                        "products/create.html",
                        form=form,
                        categories=category_list,
                        warehouses=warehouses,
                        merchants=merchants,
                        partners=partners,
                        preselected_warehouse_id=preselected_warehouse_id,
                        default_industry=default_industry,
                    )

                unit_value = request.form.get("unit") or None
                has_serial_number = request.form.get("has_serial_number") in (
                    "on",
                    "true",
                    "1",
                    True,
                )
                warranty_days_raw = request.form.get("warranty_days", "0")
                try:
                    warranty_days = int(float(warranty_days_raw or 0))
                except (ValueError, TypeError):
                    warranty_days = 0
                # Import-time excise classification — allow-list enforced here,
                # the DB stores it as a plain string.
                excise_category = (request.form.get("excise_category") or "").strip().lower()
                if excise_category not in ("tobacco", "energy_drinks", "soft_drinks"):
                    excise_category = None
                tax_category = (request.form.get("tax_category") or "standard").strip().lower()
                if tax_category not in ("standard", "zero", "exempt"):
                    tax_category = "standard"

                # Check tenant product limit
                from utils.tenant_limits import TenantLimitError, check_products_limit

                try:
                    check_products_limit()
                except TenantLimitError as e:
                    refuse(e, context="product create", category=ErrorCategory.BUSINESS)
                    return redirect(url_for("products.create"))

                product = Product(
                    name=request.form.get("name"),
                    name_ar=request.form.get("name_ar"),
                    sku=sku,
                    part_number=request.form.get("part_number"),
                    barcode=request.form.get("barcode") or generate_barcode(),
                    category_id=(form.category_id.data or None),
                    # Prices are parsed strictly: a malformed price used to
                    # become 0.0, which stores a product with a zero sale
                    # price and no error shown to the operator.
                    regular_price=_dec(request.form.get("regular_price"), "regular_price"),
                    merchant_price=_dec(request.form.get("merchant_price"), "merchant_price"),
                    merchant_share=_dec(request.form.get("merchant_share"), "merchant_share", default=Decimal("100")),
                    partner_price=_dec(request.form.get("partner_price"), "partner_price"),
                    cost_price=_dec(request.form.get("cost_price"), "cost_price"),
                    current_stock=0,
                    min_stock_alert=_dec(request.form.get("min_stock_alert"), "min_stock_alert"),
                    unit=unit_value,
                    location=request.form.get("location"),
                    description=request.form.get("description"),
                    notes=request.form.get("notes"),
                    merchant_customer_id=merchant_customer_id or None,
                    has_serial_number=has_serial_number,
                    warranty_days=warranty_days,
                    industry=request.form.get("industry", default_industry) or default_industry,
                    excise_category=excise_category,
                    tax_category=tax_category,
                )
                extra_fields = {}
                for key in request.form:
                    if key.startswith("extra_"):
                        val = request.form.get(key)
                        if val:
                            extra_fields[key[6:]] = val
                if extra_fields:
                    product.extra_fields = extra_fields
                assign_tenant_id(product, current_user)

                with atomic_transaction("product_create"):
                    if "image" in request.files:
                        file = request.files["image"]
                        if file.filename and product.tenant_id:
                            image_path = save_uploaded_file(
                                file,
                                tenant_upload_dir(product.tenant_id, "products"),
                                {"png", "jpg", "jpeg", "gif", "webp"},
                            )
                            if image_path:
                                product.image_url = image_path

                    db.session.add(product)
                    db.session.flush()
                    for tier_code, field_name in [
                        ("wholesale", "tier_wholesale_price"),
                        ("retail", "tier_retail_price"),
                        ("distributor", "tier_distributor_price"),
                        ("rep", "tier_rep_price"),
                    ]:
                        price_val = safe_float(request.form.get(field_name))
                        if price_val and price_val > 0:
                            from utils.currency_utils import resolve_tenant_base_currency

                            tier_currency = resolve_tenant_base_currency(tenant_id=product.tenant_id)
                            ProductService.create_price_tier(
                                product_id=product.id,
                                tier_code=tier_code,
                                price=price_val,
                                currency=tier_currency,
                                tenant_id=product.tenant_id,
                            )
                    if partner_rows:
                        for row in partner_rows:
                            partner_row = ProductPartner(
                                product_id=product.id,
                                partner_customer_id=row["partner_customer_id"],
                                percentage=row["percentage"],
                            )
                            assign_tenant_id(partner_row, current_user)
                            product.partner_shares.append(partner_row)

                    if initial_stock > 0:
                        StockService.add_opening_stock(
                            product_id=product.id,
                            quantity=initial_stock,
                            notes=gettext(
                                f"مخزون افتتاحي عند إضافة المنتج إلى المستودع: {warehouse.name_ar or warehouse.name}"
                            ),
                            warehouse_id=warehouse_id,
                        )

                LoggingCore.log_audit("create", "products", product.id)

                # warehouse is None whenever no warehouse was chosen, and
                # product.name is fine by then - interpolating warehouse.name
                # raised AttributeError *after* the row was created, so a
                # successful create returned 500 and rolled itself back.
                warehouse_name = (warehouse.name_ar or warehouse.name) if warehouse else ""
                flash(
                    gettext(
                        f'✓ تم إضافة المنتج "{product.name}" بنجاح إلى المستودع'
                        + (f' "{warehouse_name}"' if warehouse_name else "")
                    ),
                    "success",
                )
                return redirect(url_for("products.index"))

            except Exception as e:
                refuse(e, context="product create")
        else:
            # Form validation failed
            current_app.logger.warning(f"Form validation failed. Errors: {form.errors}")
            for field, errors in form.errors.items():
                for error in errors:
                    flash(gettext(f"⚠️ خطأ في حقل {field}: {safe_error(error, context=__name__)}"), "danger")

    category_list = ProductService.list_active_categories(get_active_tenant_id(current_user))
    warehouses = get_accessible_warehouses(current_user)
    partners_json = [{"id": p.id, "name": p.name} for p in partners]

    return render_template(
        "products/create.html",
        form=form,
        categories=category_list,
        warehouses=warehouses,
        merchants=merchants,
        partners=partners,
        partners_json=partners_json,
        preselected_warehouse_id=preselected_warehouse_id,
        default_industry=default_industry,
        categories_count=len(category_list),
    )


@products_bp.route("/<int:id>")
@login_required
@permission_required("manage_products")
def view(**kwargs):
    record_id = kwargs.pop("id")
    product = tenant_get_or_404(Product, record_id)
    if not _ensure_product_scope(product):
        return render_template("errors/403.html"), 403
    movements_query = product.stock_movements
    scoped_warehouse_ids = get_accessible_warehouse_ids(current_user)
    if branch_scope_id() is not None:
        movements_query = movements_query.filter(StockMovement.warehouse_id.in_(scoped_warehouse_ids))

    movements = movements_query.order_by(db.desc("created_at")).limit(20).all()

    product.visible_stock = StockService.get_product_stock(
        product.id, warehouse_ids=scoped_warehouse_ids or None, user=current_user
    )

    return render_template("products/view.html", product=product, movements=movements)


@products_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("manage_products")
@enforce_resource_limit("storage")
def edit(**kwargs):
    record_id = kwargs.pop("id")
    product = tenant_get_or_404(Product, record_id)
    if not _ensure_product_scope(product):
        return render_template("errors/403.html"), 403
    from forms.product import ProductForm

    form = ProductForm(obj=product)

    category_list = ProductService.list_active_categories(get_active_tenant_id(current_user))
    form.category_id.choices = [(0, gettext("بلا"))] + [(c.id, c.name) for c in category_list]
    warehouses = get_accessible_warehouses(current_user)
    merchants = ProductService.scoped_customers("merchant", branch_scope_id=branch_scope_id())
    partners = ProductService.scoped_customers("partner", branch_scope_id=branch_scope_id())
    partners_json = [{"id": p.id, "name": p.name} for p in partners]
    partner_shares_json = [
        {"partner_customer_id": s.partner_customer_id, "percentage": s.percentage}
        for s in (product.partner_shares or [])
    ]

    if request.method == "POST" and form.validate_on_submit():
        try:
            warehouse_id = request.form.get("warehouse_id", type=int)
            scoped_branch_id = branch_scope_id()
            if warehouse_id:
                ensure_warehouse_access(warehouse_id, user=current_user)
            old_stock_value = (
                StockService.get_product_stock(product.id, warehouse_id=warehouse_id, user=current_user)
                if (scoped_branch_id is not None or warehouse_id)
                else (product.current_stock or 0)
            )
            old_stock = float(old_stock_value or 0)
            new_stock = safe_float(request.form.get("current_stock"), default=old_stock)

            if new_stock is not None and new_stock < 0:
                flash(gettext("⚠️ لا يمكن أن تكون الكمية أقل من صفر."), "warning")
                return render_template(
                    "products/edit.html",
                    form=form,
                    product=product,
                    categories=category_list,
                    warehouses=warehouses,
                    merchants=merchants,
                    partners=partners,
                    partners_json=partners_json,
                    partner_shares_json=partner_shares_json,
                )

            merchant_customer_id = request.form.get("merchant_customer_id", type=int)
            if merchant_customer_id:
                merchant_customer = ProductService.find_scoped_customer(
                    merchant_customer_id, "merchant", branch_scope_id=branch_scope_id()
                )
                if not merchant_customer:
                    flash(
                        gettext("⚠️ التاجر المحدد غير موجود أو غير مُعرّف كتاجر."),
                        "warning",
                    )
                    return render_template(
                        "products/edit.html",
                        form=form,
                        product=product,
                        categories=category_list,
                        warehouses=warehouses,
                        merchants=merchants,
                        partners=partners,
                        partners_json=partners_json,
                        partner_shares_json=partner_shares_json,
                    )

            partner_rows, partner_error = _parse_product_partners(request.form)
            if partner_error:
                flash(partner_error, "warning")
                return render_template(
                    "products/edit.html",
                    form=form,
                    product=product,
                    categories=category_list,
                    warehouses=warehouses,
                    merchants=merchants,
                    partners=partners,
                )

            product.name = request.form.get("name")
            product.name_ar = request.form.get("name_ar")
            product.sku = request.form.get("sku")
            product.part_number = request.form.get("part_number")
            product.barcode = request.form.get("barcode")
            product.category_id = form.category_id.data or None
            product.regular_price = safe_float(request.form.get("regular_price"), default=0)
            product.merchant_price = safe_float(request.form.get("merchant_price"), default=None)
            product.merchant_share = safe_float(request.form.get("merchant_share"), default=100.0)
            product.partner_price = safe_float(request.form.get("partner_price"), default=None)
            product.min_stock_alert = safe_float(request.form.get("min_stock_alert"), default=0)
            unit_value = request.form.get("unit")
            if "unit" in request.form:
                product.unit = unit_value or None
            product.location = request.form.get("location")
            product.description = request.form.get("description")
            product.notes = request.form.get("notes")
            product.merchant_customer_id = merchant_customer_id or None
            product.industry = request.form.get("industry", product.industry or "general") or "general"
            excise_category = (request.form.get("excise_category") or "").strip().lower()
            product.excise_category = (
                excise_category if excise_category in ("tobacco", "energy_drinks", "soft_drinks") else None
            )
            tax_category = (request.form.get("tax_category") or "standard").strip().lower()
            product.tax_category = tax_category if tax_category in ("standard", "zero", "exempt") else "standard"
            extra_fields = dict(product.extra_fields or {})
            for key in request.form:
                if key.startswith("extra_"):
                    val = request.form.get(key)
                    if val:
                        extra_fields[key[6:]] = val
                    else:
                        extra_fields.pop(key[6:], None)
            product.extra_fields = extra_fields if extra_fields else None
            if current_user.can_see_costs():
                new_cost = safe_float(request.form.get("cost_price"), default=0)
                if new_cost != (product.cost_price or 0):
                    total_stock = StockService.get_product_stock(product.id)
                    if total_stock > 0:
                        if _wants_json():
                            return error_response(
                                message=gettext("لا يمكن تعديل سعر التكلفة لوجود مخزون. قم بتسوية المخزون أولاً."),
                                status_code=400,
                            )
                        flash(
                            gettext("⚠️ لا يمكن تعديل سعر التكلفة لوجود مخزون. قم بتسوية المخزون أولاً."),
                            "warning",
                        )
                        return render_template(
                            "products/edit.html",
                            form=form,
                            product=product,
                            categories=category_list,
                            warehouses=warehouses,
                            merchants=merchants,
                            partners=partners,
                        )
                    product.cost_price = new_cost

            if partner_rows and not product.tenant_id:
                flash(
                    gettext("⚠️ المنتج غير مرتبط بشركة — لا يمكن حفظ شركاء المنتج."),
                    "warning",
                )
                return render_template(
                    "products/edit.html",
                    form=form,
                    product=product,
                    categories=category_list,
                    warehouses=warehouses,
                    merchants=merchants,
                    partners=partners,
                )

            with atomic_transaction("product_edit"):
                product.partner_shares.clear()
                if partner_rows:
                    product_tid = int(product.tenant_id)
                    for row in partner_rows:
                        partner_customer = ProductService.find_customer_in_tenant(
                            row["partner_customer_id"], product_tid
                        )
                        if not partner_customer:
                            raise ValueError(gettext("الشريك المحدد غير موجود."))
                        p_tid = getattr(partner_customer, "tenant_id", None)
                        if p_tid is not None and int(p_tid or 0) != product_tid:
                            raise ValueError(gettext("الشريك المحدد ينتمي لشركة أخرى."))
                        product.partner_shares.append(
                            ProductPartner(
                                product_id=product.id,
                                partner_customer_id=row["partner_customer_id"],
                                percentage=row["percentage"],
                                tenant_id=product_tid,
                            )
                        )

                for tier_code, field_name in [
                    ("wholesale", "tier_wholesale_price"),
                    ("retail", "tier_retail_price"),
                    ("distributor", "tier_distributor_price"),
                    ("rep", "tier_rep_price"),
                ]:
                    price_val = safe_float(request.form.get(field_name))
                    existing = ProductService.get_price_tier(product.id, tier_code)
                    if price_val and price_val > 0:
                        if existing:
                            existing.price = price_val
                        else:
                            ProductService.create_price_tier(
                                product_id=product.id,
                                tier_code=tier_code,
                                price=price_val,
                                tenant_id=product.tenant_id,
                            )
                    elif existing:
                        existing.is_active = False
                if new_stock is not None and abs(new_stock - old_stock) > 1e-6:
                    if scoped_branch_id is not None and not warehouse_id:
                        raise ValueError(gettext("يجب اختيار مستودع التعديل عند تغيير مخزون هذا الفرع."))
                    StockService.adjust_stock(
                        product_id=product.id,
                        quantity=new_stock - old_stock,
                        notes=gettext(f"تعديل مخزون من {old_stock} إلى {new_stock}"),
                        warehouse_id=warehouse_id,
                        reference_type=GLRef.PRODUCT_UPDATE,
                        reference_id=product.id,
                    )

                if "image" in request.files:
                    file = request.files["image"]
                    if file.filename and product.tenant_id:
                        image_path = save_uploaded_file(
                            file,
                            tenant_upload_dir(product.tenant_id, "products"),
                            {"png", "jpg", "jpeg", "gif", "webp"},
                        )
                        if image_path:
                            product.image_url = image_path

            LoggingCore.log_audit("update", "products", product.id)

            flash(gettext("✅ تم تحديث بيانات المنتج بنجاح!"), "success")
            return redirect(url_for("products.view", id=product.id))

        except Exception as e:
            refuse(e, context=f"product edit {record_id}")

    category_list = ProductService.list_active_categories(get_active_tenant_id(current_user))
    product.visible_stock = StockService.get_product_stock(product.id, user=current_user)
    partners_json = [{"id": p.id, "name": p.name} for p in partners]
    partner_shares_json = [
        {"partner_customer_id": s.partner_customer_id, "percentage": s.percentage}
        for s in (product.partner_shares or [])
    ]
    return render_template(
        "products/edit.html",
        form=form,
        product=product,
        categories=category_list,
        warehouses=warehouses,
        merchants=merchants,
        partners=partners,
        partners_json=partners_json,
        partner_shares_json=partner_shares_json,
    )


@products_bp.route("/<int:id>/delete", methods=["POST"])
@login_required
@permission_required("manage_products")
def delete(**kwargs):
    """حذف (إلغاء تفعيل) المنتج - soft delete"""
    record_id = kwargs.pop("id")
    product = tenant_get_or_404(Product, record_id)
    if not _ensure_product_scope(product):
        if _wants_json():
            return error_response(message=gettext("المنتج خارج النطاق"), status_code=403)
        return render_template("errors/403.html"), 403

    try:
        from services.stock_service import StockService

        total_stock = StockService.get_product_stock(product.id, user=current_user)
        if total_stock > 0:
            if _wants_json():
                return error_response(
                    message=gettext("لا يمكن حذف منتج لديه مخزون. قم بتسوية المخزون أولاً."),
                    status_code=400,
                )
            flash(
                gettext("⚠️ لا يمكن حذف منتج لديه مخزون. قم بتسوية المخزون أولاً."),
                "warning",
            )
            return redirect(url_for("products.view", id=record_id))

        tid = get_active_tenant_id(current_user)
        sales_count, purchases_count = ProductService.transaction_counts(record_id, tid)

        with atomic_transaction("product_delete"):
            if sales_count > 0 or purchases_count > 0:
                product.is_active = False
                LoggingCore.log_audit("deactivate", "products", record_id)
            else:
                ProductService.delete_product(product, has_sales=sales_count > 0, has_purchases=purchases_count > 0)
                LoggingCore.log_audit("delete", "products", record_id)

        if sales_count > 0 or purchases_count > 0:
            if _wants_json():
                return success_response(
                    message=gettext(f'تم إلغاء تفعيل المنتج "{product.name}" (لديه عمليات مسجلة).'),
                )
            flash(
                gettext(
                    f'⚠️ تم إلغاء تفعيل المنتج "{product.name}" (لديه عمليات مسجلة).\n💡 لا يمكن حذفه نهائياً للحفاظ على السجلات.'
                ),
                "warning",
            )
        else:
            if _wants_json():
                return success_response(
                    message=gettext(f'تم حذف المنتج "{product.name}" نهائياً!'),
                )
            flash(gettext(f'✅ تم حذف المنتج "{product.name}" نهائياً!'), "success")

        return redirect(url_for("products.index"))

    except Exception as e:
        current_app.logger.error("product delete %s failed: %s", record_id, e, exc_info=True)
        if _wants_json():
            return error_response(
                message=gettext("فشل حذف المنتج. حدث خطأ غير متوقع."),
                status_code=500,
            )
        flash(gettext("❌ فشل حذف المنتج. حدث خطأ غير متوقع."), "danger")
        return redirect(url_for("products.view", id=record_id))


@products_bp.route("/api/search")
@login_required
@any_permission_required("manage_sales", "manage_purchases", "manage_products")
def api_search():
    """API endpoint للبحث عن المنتجات"""
    query = request.args.get("q", "")
    request.args.get("page", 1, type=int)
    per_page = 20

    warehouse_id = request.args.get("warehouse_id", type=int)
    warehouse_ids = [warehouse_id] if warehouse_id else get_accessible_warehouse_ids(current_user)
    products_query = StockService.get_visible_products_query(current_user)
    if query and len(query) >= 1:
        products_query = products_query.filter(
            db.or_(
                Product.name.ilike(f"%{query}%"),
                Product.sku.ilike(f"%{query}%"),
                Product.barcode.ilike(f"%{query}%"),
            )
        )
    products = products_query.order_by(Product.name).limit(per_page).all()
    stock_map = (
        get_branch_stock_map(
            product_ids=[p.id for p in products],
            warehouse_ids=warehouse_ids,
        )
        if warehouse_ids
        else {}
    )

    results = [
        {
            "id": p.id,
            "name": p.name,
            "code": p.sku or "",
            "text": f"{p.name} ({p.sku})" if p.sku else p.name,
            "sku": p.sku,
            "price": float(p.regular_price or 0),
            "stock": float(stock_map.get(p.id, p.current_stock or 0) or 0),
            "unit": p.unit,
            "is_low_stock": float(stock_map.get(p.id, p.current_stock or 0) or 0) <= float(p.min_stock_alert or 0),
        }
        for p in products
    ]

    return success_response(data=results)


@products_bp.route("/categories")
@login_required
@permission_required("manage_products")
def categories():
    category_list = ProductService.list_active_categories(get_active_tenant_id(current_user), ordered=True)
    return render_template("products/categories.html", categories=category_list)


@products_bp.route("/categories/create", methods=["POST"])
@login_required
@permission_required("manage_products")
def create_category():
    try:
        data = request.get_json(silent=True) if request.is_json else dict(request.form)
        if request.is_json and data is None:
            return error_response(message=gettext("بيانات غير صحيحة"), status_code=400)

        name, name_ar, description, err = _category_payload(data)
        if err:
            message = err
            if request.is_json:
                return error_response(message=message, status_code=400)
            flash(message, "warning")
            return redirect(url_for("products.categories"))

        tid = get_active_tenant_id(current_user)
        if _category_name_taken(tid, name):
            message = gettext("⚠️ هذه الفئة موجودة مسبقاً.")
            if request.is_json:
                return error_response(message=message, status_code=400)
            flash(message, "warning")
            return redirect(url_for("products.categories"))

        category = ProductService.create_category(
            name=name,
            name_ar=name_ar,
            description=description,
            tenant_id=tid,
        )

        with atomic_transaction("product_category_create"):
            db.session.flush()

        if request.is_json:
            return success_response(
                data={"category": _category_json(category)},
                message=gettext("تم إضافة الفئة بنجاح"),
            )

        flash(gettext("✅ تم إضافة التصنيف بنجاح!"), "success")
        return redirect(url_for("products.categories"))

    except Exception as e:
        if request.is_json:
            # Both surfaces were echoing the raw exception: the JSON body
            # (machine-readable, so a psycopg2 message reached API consumers
            # verbatim) and the flash. Both are now governed.
            refuse(e, context="product category")
            if request.is_json:
                return error_response(
                    message=ErrorMessages.unexpected_error(),
                    status_code=400,
                )
        return redirect(url_for("products.categories"))


@products_bp.route("/categories/<int:id>", methods=["GET"])
@login_required
@permission_required("manage_products")
def get_category(**kwargs):
    record_id = kwargs.pop("id")
    category = _tenant_category_or_404(record_id)
    return success_response(data={"category": _category_json(category)})


@products_bp.route("/categories/<int:id>/update", methods=["POST", "PUT"])
@login_required
@permission_required("manage_products")
def update_category(**kwargs):
    try:
        record_id = kwargs.pop("id")
        category = _tenant_category_or_404(record_id)
        data = request.get_json(silent=True) if request.is_json else dict(request.form)
        if request.is_json and data is None:
            return error_response(message=gettext("بيانات غير صحيحة"), status_code=400)

        name, name_ar, description, err = _category_payload(data)
        if err:
            if request.is_json:
                return error_response(message=err, status_code=400)
            flash(err, "warning")
            return redirect(url_for("products.categories"))

        tid = get_active_tenant_id(current_user)
        if _category_name_taken(tid, name, exclude_id=category.id):
            message = gettext("⚠️ هذه الفئة موجودة مسبقاً.")
            if request.is_json:
                return error_response(message=message, status_code=400)
            flash(message, "warning")
            return redirect(url_for("products.categories"))

        with atomic_transaction("product_category_update"):
            category.name = name
            category.name_ar = name_ar
            category.description = description
        LoggingCore.log_audit("update", "product_categories", category.id)

        if request.is_json:
            return success_response(
                data={"category": _category_json(category)},
                message=gettext("تم تحديث الفئة بنجاح"),
            )
        flash(gettext("✅ تم تحديث الفئة بنجاح!"), "success")
        return redirect(url_for("products.categories"))
    except Exception as e:
        if request.is_json:
            # Both surfaces were echoing the raw exception: the JSON body
            # (machine-readable, so a psycopg2 message reached API consumers
            # verbatim) and the flash. Both are now governed.
            refuse(e, context="product category")
            if request.is_json:
                return error_response(
                    message=ErrorMessages.unexpected_error(),
                    status_code=400,
                )
        return redirect(url_for("products.categories"))


@products_bp.route("/categories/<int:id>/delete", methods=["POST", "DELETE"])
@login_required
@permission_required("manage_products")
def delete_category(**kwargs):
    try:
        record_id = kwargs.pop("id")
        category = _tenant_category_or_404(record_id)
        tid = get_active_tenant_id(current_user)
        product_count = ProductService.count_products_in_category(tid, category.id)
        if product_count > 0:
            message = gettext(
                f"⚠️ لا يمكن حذف الفئة لأنها مرتبطة بـ {product_count} منتج. انقل المنتجات لفئة أخرى أولاً."
            )
            if request.is_json:
                return error_response(
                    message=message,
                    status_code=400,
                    meta={"product_count": product_count},
                )
            flash(message, "warning")
            return redirect(url_for("products.categories"))

        with atomic_transaction("product_category_delete"):
            category.is_active = False
        LoggingCore.log_audit("delete", "product_categories", category.id)

        if request.is_json:
            return success_response(message=gettext("تم حذف الفئة بنجاح"))
        flash(gettext("✅ تم حذف الفئة بنجاح!"), "success")
        return redirect(url_for("products.categories"))
    except Exception as e:
        if request.is_json:
            # Both surfaces were echoing the raw exception: the JSON body
            # (machine-readable, so a psycopg2 message reached API consumers
            # verbatim) and the flash. Both are now governed.
            refuse(e, context="product category")
            if request.is_json:
                return error_response(
                    message=ErrorMessages.unexpected_error(),
                    status_code=400,
                )
        return redirect(url_for("products.categories"))


def _get_alternative_warehouses(product_id, exclude_warehouse_id):
    """Return structured list of alternative warehouses with available stock
    for *product_id*, excluding *exclude_warehouse_id*.

    Uses StockService.get_product_stock per warehouse since
    get_branch_stock_map aggregates across all warehouse IDs."""
    accessible = get_accessible_warehouses(current_user)
    alt_warehouses = [w for w in accessible if not exclude_warehouse_id or w.id != exclude_warehouse_id]
    if not alt_warehouses:
        return []
    results = []
    for w in alt_warehouses:
        wh_stock = StockService.get_product_stock(product_id, warehouse_id=w.id, user=current_user)
        if wh_stock and wh_stock > 0:
            results.append(
                {
                    "warehouse_id": w.id,
                    "name": w.name,
                    "name_ar": getattr(w, "name_ar", None),
                    "available_stock": float(wh_stock),
                }
            )
    return results


def _wants_json():
    """Return True when the incoming request expects a JSON response.

    Checks both ``request.is_json`` (Content-Type: application/json) and
    the ``X-Requested-With: XMLHttpRequest`` header used by many front-end
    frameworks."""
    return request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest"


@products_bp.route("/<int:id>/adjust-stock", methods=["POST"])
@login_required
@permission_required("manage_products")
def adjust_stock(**kwargs):
    record_id = kwargs.pop("id")
    product = tenant_get_or_404(Product, record_id)
    if not _ensure_product_scope(product):
        return error_response(
            message=gettext("المنتج خارج نطاق الفرع الحالي"),
            status_code=403,
        )

    try:
        adjustment_type = request.form.get("adjustment_type")
        try:
            quantity = require_float(str(request.form.get("quantity", 0)))
        except ValueError:
            return error_response(message=gettext("الكمية غير صحيحة"), status_code=422)
        # Stock is exact-decimal everywhere else: get_product_stock returns a
        # Decimal and Product.current_stock is Numeric. Adding this float to it
        # raised "unsupported operand type(s) for +: 'Decimal' and 'float'", so
        # /products/<id>/adjust-stock returned 500 on every call against a
        # product that had stock. Decimal(str(x)) goes through the text form
        # rather than the binary one, so 0.1 stays 0.1.
        quantity = Decimal(str(quantity))
        reason = request.form.get("reason", "adjustment")
        notes = request.form.get("notes", "")
        warehouse_id = request.form.get("warehouse_id", type=int)
        scoped_branch_id = branch_scope_id()
        warehouse = None
        if warehouse_id:
            warehouse = ensure_warehouse_access(warehouse_id, user=current_user)
        elif scoped_branch_id is not None:
            accessible_warehouses = get_accessible_warehouses(current_user)
            if len(accessible_warehouses) == 1:
                warehouse = accessible_warehouses[0]
            else:
                return error_response(
                    message=gettext("يجب اختيار مستودع داخل الفرع الحالي لتعديل المخزون"),
                    status_code=400,
                )

        if quantity <= 0:
            return error_response(
                message=gettext("الكمية يجب أن تكون أكبر من صفر"),
                status_code=400,
            )

        old_stock = (
            StockService.get_product_stock(
                product.id,
                warehouse_id=(warehouse.id if warehouse else None),
                user=current_user,
            )
            if (warehouse or scoped_branch_id is not None)
            else product.current_stock
        )
        # Coerced here, not only at the quantity. get_product_stock already
        # returns a Decimal, but the other branch reads product.current_stock
        # straight off the in-memory instance - which is whatever Python value
        # was assigned to it (a float from a fixture or a bulk adjustment, an
        # int from the column default) until the row is reloaded from the
        # database. Adding a Decimal to that raised
        # "unsupported operand type(s) for +: 'float' and 'decimal.Decimal'"
        # and the route answered 500. Decimal(str(x)) goes through the text
        # form rather than the binary one, so 0.1 stays 0.1.
        old_stock = Decimal(str(old_stock if old_stock is not None else 0))

        if adjustment_type == "add":
            new_stock = old_stock + quantity
        elif adjustment_type == "subtract":
            new_stock = old_stock - quantity
            if new_stock < 0:
                try:
                    alternatives = _get_alternative_warehouses(product.id, warehouse.id if warehouse else None)
                except Exception:
                    alternatives = []
                return error_response(
                    message=gettext("لا يمكن أن يكون المخزون سالباً — المخزون المتاح غير كافٍ"),
                    status_code=400,
                    meta={
                        "insufficient": True,
                        "current_warehouse_id": warehouse.id if warehouse else None,
                        "requested_quantity": float(quantity),
                        "available_stock": float(old_stock),
                        "alternative_locations": alternatives,
                    },
                )
        elif adjustment_type == "set":
            new_stock = quantity
        else:
            return error_response(message=gettext("نوع التعديل غير صحيح"), status_code=400)

        with atomic_transaction("product_adjust_stock"):
            delta = quantity if adjustment_type != "set" else (new_stock - old_stock)
            StockService.adjust_stock(
                product_id=product.id,
                quantity=delta if adjustment_type != "subtract" else -quantity,
                notes=notes or gettext(f"تعديل يدوي - {reason}"),
                warehouse_id=warehouse.id if warehouse else None,
            )

        LoggingCore.log_audit(
            "update",
            "products",
            product.id,
            {"message": gettext(f"تعديل مخزون: {old_stock} → {new_stock}")},
        )

        # Float in the payload, Decimal in the arithmetic. success_response
        # hands the value straight to the JSON encoder, which renders a Decimal
        # as a *string* - so clients reading data.new_stock got "110.0" and had
        # to compare it as text, or to coerce it themselves. The arithmetic
        # above stays exact; only what crosses the wire is widened.
        return success_response(
            data={"new_stock": float(new_stock)},
            message=gettext(f"✅ تم تعديل المخزون بنجاح من {old_stock} إلى {new_stock}"),
        )

    except Exception:
        current_app.logger.exception("Product stock update failed")
        return error_response(message=gettext("تعذر تحديث المخزون حالياً"), status_code=500)


@products_bp.route("/<int:id>/print-label")
@login_required
@permission_required("view_products")
def print_label(**kwargs):
    from services.label_print_service import get_single_label_html

    record_id = kwargs.pop("id")
    tenant_id = get_active_tenant_id(current_user)
    product = tenant_get_or_404(Product, record_id, tenant_id)
    branch_id = None
    try:
        from utils.decorators import report_branch_scope_id

        branch_id = report_branch_scope_id()
    except Exception:
        current_app.logger.exception("Failed to resolve branch scope for single label print")
    return get_single_label_html(product, branch_id=branch_id, tenant_id=tenant_id)


@products_bp.route("/print-labels", methods=["POST"])
@login_required
@permission_required("view_products")
def print_labels():
    from services.label_print_service import get_product_labels_html

    ids = (
        (request.get_json(silent=True) or {}).get("product_ids", [])
        if request.is_json
        else request.form.getlist("product_ids")
    )
    ids = [int(i) for i in ids if str(i).isdigit()]
    if not ids:
        flash(gettext("اختر منتجات للطباعة."), "warning")
        return redirect(url_for("products.index"))
    tenant_id = get_active_tenant_id(current_user)
    branch_id = None
    try:
        from utils.decorators import report_branch_scope_id

        branch_id = report_branch_scope_id()
    except Exception:
        current_app.logger.exception("Failed to resolve branch scope for batch label print")
    return get_product_labels_html(ids, tenant_id, branch_id=branch_id)


# ============================================================
# Enhanced Product Import Routes
# ============================================================


@products_bp.route("/import/jobs")
@login_required
@permission_required("manage_products")
def import_jobs():
    """List all import jobs for the current tenant."""
    tid = get_active_tenant_id(current_user)
    page = request.args.get("page", 1, type=int)
    status_filter = request.args.get("status", "")

    query = ProductImportJob.query.filter_by(tenant_id=tid).order_by(ProductImportJob.created_at.desc())

    if status_filter:
        with contextlib.suppress(ValueError):
            query = query.filter(ProductImportJob.status == ProductImportJobStatus(status_filter))

    pagination = query.paginate(page=page, per_page=20, error_out=False)
    return render_template("products/import_jobs.html", pagination=pagination, status_filter=status_filter)


@products_bp.route("/import/jobs/<int:job_id>")
@login_required
@permission_required("manage_products")
def import_job_detail(job_id: int):
    """View import job details with progress."""
    tid = get_active_tenant_id(current_user)
    job = ProductImportJob.query.filter_by(id=job_id, tenant_id=tid).first_or_404()
    return render_template("products/import_job_detail.html", job=job)


@products_bp.route("/import/jobs/<int:job_id>/progress")
@login_required
@permission_required("manage_products")
def import_job_progress(job_id: int):
    """Get job progress for AJAX polling."""
    tid = get_active_tenant_id(current_user)
    job = ProductImportJob.query.filter_by(id=job_id, tenant_id=tid).first_or_404()
    return jsonify(job.to_dict(include_details=True))


@products_bp.route("/import/jobs/<int:job_id>/confirm", methods=["POST"])
@login_required
@permission_required("manage_products")
def import_job_confirm(job_id: int):
    """Confirm a dry-run and execute the *same* upload for real.

    The bytes were persisted on the job when the preview was created (in its
    JSON summary), so no second upload is needed and the import goes through
    the identical worker path and tenant checks as the original file.
    """
    from services.import_job_service import _UPLOAD_PAYLOAD_KEY, process_product_import_task

    tid = get_active_tenant_id(current_user)
    job = ProductImportJob.query.filter_by(id=job_id, tenant_id=tid).first_or_404()

    if job.status != ProductImportJobStatus.DRY_RUN_COMPLETE:
        flash(gettext("لا يمكن تأكيد هذا الاستيراد."), "warning")
        return redirect(url_for("products.import_job_detail", job_id=job.id))

    summary = job.summary if isinstance(job.summary, dict) else {}
    payload = summary.get(_UPLOAD_PAYLOAD_KEY) if isinstance(summary.get(_UPLOAD_PAYLOAD_KEY), dict) else None
    if not payload or not payload.get("content_b64"):
        flash(gettext("انتهت صلاحية بيانات المعاينة — أعد رفع الملف."), "danger")
        return redirect(url_for("products.import_products"))

    filename = str(payload.get("filename") or job.original_filename or "import.xlsx")

    with atomic_transaction("import_job_confirm"):
        job.status = ProductImportJobStatus.PENDING
        job.is_dry_run = False
        job.completed_at = None
        job.started_at = None
        job.processed_rows = 0
        job.success_count = 0
        job.error_count = 0
        job.errors = []
        job.warnings = []
        job.created_product_ids = []
        job.updated_product_ids = []
        db.session.flush()

        task = process_product_import_task.delay(
            job.id,
            payload["content_b64"],
            filename,
            bool(job.update_existing),
            job.tenant_id,
        )
        job.celery_task_id = task.id
        db.session.flush()

    flash(gettext("تم تأكيد الاستيراد. جاري التنفيذ..."), "info")
    return redirect(url_for("products.import_job_detail", job_id=job.id))


@products_bp.route("/import/jobs/<int:job_id>/cancel", methods=["POST"])
@login_required
@permission_required("manage_products")
def import_job_cancel(job_id: int):
    """Cancel a pending/queued/running import and revoke its Celery task."""
    tid = get_active_tenant_id(current_user)
    job = ProductImportJob.query.filter_by(id=job_id, tenant_id=tid).first_or_404()
    if not job.can_cancel:
        flash(gettext("لا يمكن إلغاء هذا الاستيراد في حالته الحالية."), "warning")
        return redirect(url_for("products.import_job_detail", job_id=job.id))

    task_id = job.celery_task_id
    with atomic_transaction("import_job_cancel"):
        job.status = ProductImportJobStatus.CANCELLED
        job.completed_at = datetime.now(UTC)
        job.celery_task_id = None
        db.session.flush()

    if task_id:
        try:
            from services.celery_tasks import celery

            celery.control.revoke(task_id, terminate=True, signal="SIGTERM")
        except Exception:
            current_app.logger.warning("Could not revoke import task %s", task_id, exc_info=True)

    flash(gettext("تم إلغاء الاستيراد."), "info")
    return redirect(url_for("products.import_job_detail", job_id=job.id))


@products_bp.route("/import/jobs/<int:job_id>/retry", methods=["POST"])
@login_required
@permission_required("manage_products")
def import_job_retry(job_id: int):
    """Re-enqueue a failed/cancelled job with its original bytes and options."""
    from services.import_job_service import _UPLOAD_PAYLOAD_KEY, process_product_import_task

    tid = get_active_tenant_id(current_user)
    job = ProductImportJob.query.filter_by(id=job_id, tenant_id=tid).first_or_404()
    if not job.can_retry:
        flash(gettext("لا يمكن إعادة محاولة هذا الاستيراد."), "warning")
        return redirect(url_for("products.import_job_detail", job_id=job.id))

    summary = job.summary if isinstance(job.summary, dict) else {}
    payload = summary.get(_UPLOAD_PAYLOAD_KEY) if isinstance(summary.get(_UPLOAD_PAYLOAD_KEY), dict) else None
    # Older queued jobs carried the bytes in the Celery message only. Retry is
    # only offered when the preview/retry payload was persisted.
    if not payload or not payload.get("content_b64"):
        flash(gettext("لا تتوفر بيانات الملف الأصلي لإعادة المحاولة — أعد رفعه."), "danger")
        return redirect(url_for("products.import_products"))

    with atomic_transaction("import_job_retry"):
        job.status = ProductImportJobStatus.PENDING
        job.is_dry_run = False
        job.completed_at = None
        job.started_at = None
        job.processed_rows = 0
        job.success_count = 0
        job.error_count = 0
        job.errors = []
        job.warnings = []
        job.created_product_ids = []
        job.updated_product_ids = []
        db.session.flush()

        task = process_product_import_task.delay(
            job.id,
            str(payload["content_b64"]),
            str(payload.get("filename") or job.original_filename or "import.xlsx"),
            bool(job.update_existing),
            job.tenant_id,
        )
        job.celery_task_id = task.id
        db.session.flush()

    flash(gettext("تمت إعادة جدولة الاستيراد."), "info")
    return redirect(url_for("products.import_job_detail", job_id=job.id))


@products_bp.route("/import/jobs/<int:job_id>/rollback", methods=["POST"])
@login_required
@permission_required("manage_products")
def import_job_rollback(job_id: int):
    """Rollback a completed import job (guarded against later activity)."""
    from services.import_job_service import ImportJobService

    tid = get_active_tenant_id(current_user)
    job = ProductImportJob.query.filter_by(id=job_id, tenant_id=tid).first_or_404()

    if not job.can_rollback:
        flash(gettext("يمكن التراجع فقط عن استيراد مكتمل لم تتم معالجته مسبقاً."), "warning")
        return redirect(url_for("products.import_job_detail", job_id=job.id))

    guard_errors = ImportJobService.rollback_guard_errors(job)
    if guard_errors:
        flash(gettext("لا يمكن التراجع: ") + "; ".join(guard_errors[:2]), "danger")
        return redirect(url_for("products.import_job_detail", job_id=job.id))

    reason = request.form.get("reason", "").strip() or None
    try:
        with atomic_transaction("import_job_rollback_create"):
            rollback_job = ImportJobService.create_rollback_job(job.id, current_user.id, reason)
    except ValueError as exc:
        flash(
            gettext("لا يمكن التراجع: {ref}").format(ref=safe_error(exc, context="products.import_job_rollback")),
            "danger",
        )
        return redirect(url_for("products.import_job_detail", job_id=job.id))

    # Queue rollback task only after the rollback job is committed, so the
    # worker can see the record it has to process.
    from services.import_job_service import process_product_import_rollback_task

    process_product_import_rollback_task.delay(rollback_job.id)

    flash(gettext("تم بدء عملية التراجع في الخلفية."), "info")
    return redirect(url_for("products.import_job_detail", job_id=rollback_job.id))


@products_bp.route("/import/templates")
@login_required
@permission_required("manage_products")
def import_templates():
    """Manage import templates."""
    tid = get_active_tenant_id(current_user)
    templates = ProductImportTemplate.query.filter_by(tenant_id=tid).all()
    return render_template("products/import_templates.html", templates=templates)


@products_bp.route("/import/templates/create", methods=["GET", "POST"])
@login_required
@permission_required("manage_products")
def import_template_create():
    tid = get_active_tenant_id(current_user)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        column_mapping = request.form.get("column_mapping", "{}")
        default_values = request.form.get("default_values", "{}")
        required_fields = request.form.get("required_fields", "[]")
        is_default = request.form.get("is_default") == "on"

        try:
            import json

            column_mapping = json.loads(column_mapping)
            default_values = json.loads(default_values)
            required_fields = json.loads(required_fields)
        except json.JSONDecodeError:
            flash(gettext("تنسيق JSON غير صحيح."), "danger")
            return redirect(request.url)

        template = ProductImportTemplate(
            tenant_id=tid,
            user_id=current_user.id,
            name=name,
            description=description,
            column_mapping=column_mapping,
            default_values=default_values,
            required_fields=required_fields,
            is_default=is_default,
        )
        with atomic_transaction("import_template_create"):
            db.session.add(template)
            db.session.flush()
        flash(gettext("تم إنشاء القالب بنجاح."), "success")
        return redirect(url_for("products.import_templates"))

    return render_template("products/import_template_form.html")


@products_bp.route("/import/templates/<int:template_id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("manage_products")
def import_template_edit(template_id: int):
    tid = get_active_tenant_id(current_user)
    template = ProductImportTemplate.query.filter_by(id=template_id, tenant_id=tid).first_or_404()

    if request.method == "POST":
        template.name = request.form.get("name", "").strip()
        template.description = request.form.get("description", "").strip()

        try:
            import json

            template.column_mapping = json.loads(request.form.get("column_mapping", "{}"))
            template.default_values = json.loads(request.form.get("default_values", "{}"))
            template.required_fields = json.loads(request.form.get("required_fields", "[]"))
        except json.JSONDecodeError:
            flash(gettext("تنسيق JSON غير صحيح."), "danger")
            return redirect(request.url)

        template.is_default = request.form.get("is_default") == "on"
        with atomic_transaction("import_template_update"):
            db.session.flush()
        flash(gettext("تم تحديث القالب بنجاح."), "success")
        return redirect(url_for("products.import_templates"))

    return render_template("products/import_template_form.html", template=template)


@products_bp.route("/import/templates/<int:template_id>/delete", methods=["POST"])
@login_required
@permission_required("manage_products")
def import_template_delete(template_id: int):
    tid = get_active_tenant_id(current_user)
    template = ProductImportTemplate.query.filter_by(id=template_id, tenant_id=tid).first_or_404()
    with atomic_transaction("import_template_delete"):
        db.session.delete(template)
        db.session.flush()
    flash(gettext("تم حذف القالب."), "success")
    return redirect(url_for("products.import_templates"))


# ============================================================
# Bulk API Endpoint
# ============================================================


@products_bp.route("/api/products/bulk", methods=["POST"])
@login_required
@permission_required("manage_products")
def api_products_bulk():
    """Bulk create/update products via JSON API."""
    from utils.db_safety import atomic_transaction

    if not request.is_json:
        return error_response(message="Content-Type must be application/json", status_code=415)

    data = request.get_json(silent=True)
    if data is None:
        return error_response(message="Invalid JSON payload", status_code=400)
    products_data = data.get("products", [])
    update_existing = data.get("update_existing", False)

    if not products_data:
        return error_response(message="No products provided", status_code=400)

    tid = get_active_tenant_id(current_user)
    service = ProductImportService(tid, current_user.id)

    # Convert to DataFrame
    import pandas as pd

    df = pd.DataFrame(products_data)

    with atomic_transaction("api_products_bulk"):
        results = service.process_dataframe(df, update_existing=update_existing, dry_run=False)

    return success_response(
        data={
            "created": len(results["created_ids"]),
            "updated": len(results["updated_ids"]),
            "errors": results["errors"],
            "created_ids": results["created_ids"],
            "updated_ids": results["updated_ids"],
        }
    )


# ============================================================
# OCR Endpoints
# ============================================================


@products_bp.route("/ocr/scan", methods=["POST"])
@login_required
@permission_required("manage_products")
def ocr_scan():
    """Extract products from invoice/box image using OCR."""
    from services.ocr_service import InvoiceParser, OCRService

    if "file" not in request.files:
        return error_response(message="No file uploaded", status_code=400)

    file = request.files["file"]
    if file.filename == "":
        return error_response(message="No file selected", status_code=400)

    if not OCRService.is_available():
        return error_response(message="OCR service not available. Install tesseract-ocr.", status_code=503)

    file_bytes = file.read()

    try:
        if request.form.get("parse_invoice") == "true":
            parser = InvoiceParser(OCRService())
            result = parser.parse_invoice(file_bytes, file.filename)
        else:
            ocr_service = OCRService()
            result = {"products": ocr_service.extract_products_from_image(file_bytes)}

        return success_response(data=result)
    except Exception:
        current_app.logger.exception("OCR processing failed")
        return error_response(message=gettext("فشل معالجة OCR."), status_code=500)


# Mobile/Barcode Scanner API
@products_bp.route("/api/products/by-barcode/<barcode>")
@login_required
@permission_required("view_products")
def api_product_by_barcode(barcode: str):
    """Look up product by barcode for mobile scanner."""
    tid = get_active_tenant_id(current_user)
    product = Product.query.filter_by(barcode=barcode, tenant_id=tid, is_active=True).first()
    if not product:
        return error_response(message="Product not found", status_code=404)

    return success_response(data=product.to_dict(include_cost=current_user.has_permission("manage_products")))


@products_bp.route("/api/products/by-sku/<sku>")
@login_required
@permission_required("view_products")
def api_product_by_sku(sku: str):
    """Look up product by SKU for mobile scanner."""
    tid = get_active_tenant_id(current_user)
    product = Product.query.filter_by(sku=sku, tenant_id=tid, is_active=True).first()
    if not product:
        return error_response(message="Product not found", status_code=404)

    return success_response(data=product.to_dict(include_cost=current_user.has_permission("manage_products")))
