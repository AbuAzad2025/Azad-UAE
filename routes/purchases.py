from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import gettext
from flask_login import current_user, login_required

from extensions import db, limiter
from models import Product, Purchase
from services.currency_service import CurrencyService
from services.logging_core import LoggingCore
from services.purchase_service import PurchaseService
from utils.api_response import error_response, success_response
from utils.branching import (
    ensure_warehouse_access,
    get_accessible_warehouses,
    get_active_branch_id,
    should_show_all_branch_columns,
)
from utils.currency_utils import get_system_default_currency, resolve_default_currency
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import ErrorCategory, refuse
from utils.gl_reference_types import GLRef
from utils.numeric_input import parse_decimal_field
from utils.tenanting import get_active_tenant_id, tenant_get_or_404, tenant_query

purchases_bp = Blueprint("purchases", __name__, url_prefix="/purchases")


def _parse_optional_purchase_rate(raw):
    """Strictly parse an optional exchange rate; reject invalid/non-positive."""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        rate = Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid exchange rate: {raw!r}") from exc
    if rate <= 0:
        raise ValueError(f"Invalid exchange rate: {raw!r}")
    return rate


def safe_float(value, default=0.0):
    """Parse a float from form data — returns *default* on empty/invalid input."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return default
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


def _dec(value, field: str, default=Decimal("0")):
    """Parse a money/rate field strictly.

    Empty -> *default* (the field was not supplied). Anything that is not a
    number -> ValueError naming the field, so the operator is told instead of
    the document silently carrying a zero.
    """
    return parse_decimal_field(value, default=default, field=field)


@purchases_bp.route("/")
@login_required
@permission_required("manage_purchases")
def index():
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)
    search = request.args.get("search", "", type=str)
    status_filter = request.args.get("status", "confirmed", type=str)
    if status_filter not in {"all", "confirmed", "cancelled", "draft"}:
        status_filter = "confirmed"

    query = tenant_query(Purchase)
    if search:
        search_filter = f"%{search}%"
        query = query.filter(
            db.or_(
                Purchase.purchase_number.ilike(search_filter),
                Purchase.supplier_name.ilike(search_filter),
            )
        )
    if status_filter != "all":
        query = query.filter_by(status=status_filter)
    from utils.decorators import branch_scope_id

    branch_id = branch_scope_id()
    if branch_id is not None:
        query = query.filter(Purchase.branch_id == branch_id)
    pagination = query.order_by(Purchase.purchase_date.desc()).paginate(page=page, per_page=per_page, error_out=False)

    return render_template(
        "purchases/index.html",
        purchases=pagination.items,
        pagination=pagination,
        show_branch_columns=should_show_all_branch_columns(current_user),
        status_filter=status_filter,
        search=search,
    )


@purchases_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("manage_purchases")
@limiter.limit("10 per minute", methods=["POST"])
def create():
    warehouse_id_val = request.form.get("warehouse_id", type=int) if request.method == "POST" else None

    if request.method == "POST":
        try:
            current_app.logger.info("POST request received for purchase creation")

            warehouse_id_val = request.form.get("warehouse_id", type=int)
            if not warehouse_id_val:
                flash(gettext("⚠️ يجب اختيار المستودع الذي ستُضاف إليه البضاعة."), "danger")
                return redirect(url_for("purchases.create"))
            ensure_warehouse_access(warehouse_id_val, user=current_user)

            # Parse Lines
            lines_data = []
            line_count = int(request.form.get("line_count", 0))

            for i in range(line_count):
                product_id = request.form.get(f"lines[{i}][product_id]", type=int)
                # A malformed amount used to become None and then zero: the
                # line was booked at no cost at all.
                quantity = _dec(request.form.get(f"lines[{i}][quantity]"), f"lines[{i}][quantity]")
                unit_cost = _dec(request.form.get(f"lines[{i}][unit_cost]"), f"lines[{i}][unit_cost]")
                discount_percent = _dec(
                    request.form.get(f"lines[{i}][discount_percent]"),
                    f"lines[{i}][discount_percent]",
                )
                serials_raw = request.form.get(f"lines[{i}][serials]", "")
                serials = [s.strip() for s in serials_raw.split("\n") if s.strip()] if serials_raw else []
                if product_id and quantity and quantity > 0:
                    lines_data.append(
                        {
                            "product_id": product_id,
                            "quantity": quantity,
                            "unit_cost": unit_cost,
                            "discount_percent": discount_percent,
                            "serials": serials,
                        }
                    )

            # Create Purchase via Service
            try:
                from models import Tenant

                default_currency = resolve_default_currency()
            except Exception:
                default_currency = get_system_default_currency()

            with atomic_transaction("purchase_creation"):
                purchase = PurchaseService.create_purchase(
                    user=current_user,
                    supplier_data={
                        "supplier_id": request.form.get("supplier_id", type=int),
                        "supplier_name": request.form.get("supplier_name", ""),
                        "phone": request.form.get("supplier_phone", ""),
                        "email": request.form.get("supplier_email", ""),
                    },
                    lines_data=lines_data,
                    warehouse_id=warehouse_id_val,
                    currency=request.form.get("currency") or default_currency,
                    # Strictly parse an optional manual rate: missing -> None;
                    # invalid/non-positive -> reject (not silently 1.0).
                    user_exchange_rate=_parse_optional_purchase_rate(request.form.get("exchange_rate")),
                    # Money and rates are parsed strictly. A malformed
                    # customs duty used to become None, which the service
                    # reads as "not specified" and replaces with the
                    # country's statutory default - a different number from
                    # the operator's, with no warning.
                    discount_amount=_dec(request.form.get("discount_amount"), "discount_amount"),
                    tax_rate=_dec(request.form.get("tax_rate"), "tax_rate", default=None),
                    notes=request.form.get("notes"),
                    freight=_dec(request.form.get("freight"), "freight"),
                    insurance=_dec(request.form.get("insurance"), "insurance"),
                    # Blank means "not specified" — an import then picks up the
                    # country's statutory default. "0" is an explicit zero.
                    customs_duty=_dec(request.form.get("customs_duty"), "customs_duty", default=None),
                    excise_amount=_dec(request.form.get("excise_amount"), "excise_amount", default=None),
                    other_landed_cost=_dec(request.form.get("other_landed_cost"), "other_landed_cost"),
                    is_import=(request.form.get("is_import") or "").lower() in ("1", "on", "true", "yes"),
                )

            flash(gettext("✅ تم إنشاء فاتورة الشراء بنجاح!"), "success")
            return redirect(url_for("purchases.view", id=purchase.id))

        except ValueError as e:
            refuse(e, context="purchase create", category=ErrorCategory.VALIDATION)
        except Exception as e:
            refuse(e, context="purchase create")

    try:
        from models import Tenant

        tenant = Tenant.get_current(user=current_user)
        base_currency = resolve_default_currency(tenant)
    except Exception:
        base_currency = get_system_default_currency()
    exchange_rates = CurrencyService.get_all_rates(base_currency)
    warehouses = get_accessible_warehouses(current_user)

    from utils.tax_settings import get_prices_include_vat

    prices_include_vat = get_prices_include_vat(
        tenant_id=get_active_tenant_id(current_user), branch_id=get_active_branch_id()
    )
    tenant_currency_symbol = base_currency

    return render_template(
        "purchases/create.html",
        exchange_rates=exchange_rates,
        warehouses=warehouses,
        prices_include_vat=prices_include_vat,
        tenant_currency_symbol=tenant_currency_symbol,
    )


@purchases_bp.route("/<int:id>")
@login_required
@permission_required("manage_purchases")
def view(**kwargs):
    record_id = kwargs.pop("id")
    purchase = tenant_get_or_404(Purchase, record_id)
    from utils.decorators import branch_scope_id

    scoped_branch_id = branch_scope_id()
    if scoped_branch_id is not None and purchase.branch_id != scoped_branch_id:
        return render_template("errors/403.html"), 403
    return render_template("purchases/view.html", purchase=purchase)


@purchases_bp.route("/<int:id>/print")
@login_required
@permission_required("manage_purchases")
def print_purchase(**kwargs):
    record_id = kwargs.pop("id")
    purchase = tenant_get_or_404(Purchase, record_id)
    from utils.decorators import branch_scope_id

    scoped_branch_id = branch_scope_id()
    if scoped_branch_id is not None and purchase.branch_id != scoped_branch_id:
        return render_template("errors/403.html"), 403
    from services.invoice_profile_service import get_company_print_context
    from utils.qr_generator import generate_qr_data_url
    from utils.tenant_branding import get_print_header_context

    tid = purchase.tenant_id
    tenant, settings, company = get_company_print_context(tenant_id=tid)
    print_branding = get_print_header_context(tid, profile=settings)
    qr_data_url = ""
    if settings and settings.enable_qr_code:
        from services.document_verification_service import DocumentVerificationService

        ver = DocumentVerificationService.get_or_create_verification("purchase", purchase.id, tid)
        if ver:
            ver_url = url_for("public.verify_document", token=ver.public_token, _external=True)
            qr_data_url = generate_qr_data_url(ver_url)
    return render_template(
        "purchases/print.html",
        purchase=purchase,
        company=company,
        settings=settings,
        print_branding=print_branding,
        print_tenant_id=tid,
        qr_data_url=qr_data_url,
    )


@purchases_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("manage_purchases")
def edit(**kwargs):
    """تعديل فاتورة شراء - الملاحظات والخصم فقط"""
    record_id = kwargs.pop("id")
    purchase = tenant_get_or_404(Purchase, record_id)
    from utils.decorators import branch_scope_id

    scoped_branch_id = branch_scope_id()
    if scoped_branch_id is not None and purchase.branch_id != scoped_branch_id:
        return render_template("errors/403.html"), 403

    if purchase.get_paid_amount() > 0:
        flash(
            gettext("⚠️ لا يمكن تعديل فاتورة شراء تم الدفع عليها.\n💡 للحفاظ على السجلات المحاسبية."),
            "danger",
        )
        return redirect(url_for("purchases.view", id=record_id))

    if request.method == "POST":
        try:
            purchase.notes = request.form.get("notes", "")

            with atomic_transaction("purchase_edit"):
                db.session.flush()
            LoggingCore.log_audit("update", "purchases", record_id)

            flash(gettext("✅ تم تحديث فاتورة الشراء بنجاح!"), "success")
            return redirect(url_for("purchases.view", id=record_id))

        except Exception as e:
            refuse(e, context=f"purchase edit {record_id}")

    return render_template("purchases/edit.html", purchase=purchase)


@purchases_bp.route("/<int:id>/delete", methods=["POST"])
@login_required
@permission_required("manage_purchases")
def delete(**kwargs):
    """حذف (أرشفة) فاتورة شراء"""
    from services.archive_service import ArchiveService

    record_id = kwargs.pop("id")
    purchase = tenant_get_or_404(Purchase, record_id)
    from utils.decorators import branch_scope_id

    scoped_branch_id = branch_scope_id()
    if scoped_branch_id is not None and purchase.branch_id != scoped_branch_id:
        return render_template("errors/403.html"), 403

    has_links = False

    if purchase.get_paid_amount() > 0:
        has_links = True

    linked_cheques = PurchaseService.count_linked_cheques(purchase.id, tenant_id=purchase.tenant_id)
    if linked_cheques > 0:
        has_links = True

    has_stock = PurchaseService.has_stock_movements(purchase.id)

    try:
        if has_links:
            archive_service = ArchiveService()
            archive_service.archive_record(
                "purchases",
                purchase,
                reason=gettext("تم أرشفة الفاتورة لوجود مدفوعات أو شيكات"),
            )

            LoggingCore.log_audit("archive", "purchases", record_id)
            with atomic_transaction("purchase_archive"):
                db.session.flush()
            flash(
                gettext(f'✅ تم أرشفة فاتورة الشراء "{purchase.purchase_number}" (لوجود ارتباطات مالية)'),
                "warning",
            )
        elif has_stock:
            flash(
                gettext(
                    f'⚠️ لا يمكن حذف فاتورة الشراء "{purchase.purchase_number}" لأنها أثرت على المخزون. يمكنك أرشفتها بدلاً من ذلك.'
                ),
                "warning",
            )
            archive_service = ArchiveService()
            archive_service.archive_record(
                "purchases",
                purchase,
                reason=gettext("تم أرشفة الفاتورة لوجود حركة مخزون"),
            )
            LoggingCore.log_audit("archive", "purchases", record_id)
            with atomic_transaction("purchase_archive_fallback"):
                db.session.flush()
        else:
            with atomic_transaction("purchase_delete"):
                from services.gl_service import GLService

                GLService.reverse_entry(
                    reference_type=GLRef.PURCHASE,
                    reference_id=purchase.id,
                    description=f"Reverse Purchase {purchase.purchase_number} (Deleted)",
                    tenant_id=purchase.tenant_id,
                )

                # delete_purchase owns the AP reversal. Reversing it here as
                # well used to touch total_paid_aed twice and corrupt AP.
                PurchaseService.delete_purchase(purchase)
                LoggingCore.log_audit("delete", "purchases", record_id)
            flash(
                gettext(f'✅ تم حذف فاتورة الشراء "{purchase.purchase_number}" نهائياً'),
                "success",
            )

        return redirect(url_for("purchases.index"))

    except Exception as e:
        refuse(e, context=f"purchase delete {record_id}")
        return redirect(url_for("purchases.view", id=record_id))


@purchases_bp.route("/<int:id>/cancel", methods=["POST"])
@login_required
@permission_required("manage_purchases")
def cancel(**kwargs):
    """إلغاء فاتورة شراء مع عكس القيد المحاسبي والمخزون ورصيد المورد"""
    record_id = kwargs.pop("id")
    purchase = tenant_get_or_404(Purchase, record_id)
    from utils.decorators import branch_scope_id

    scoped_branch_id = branch_scope_id()
    if scoped_branch_id is not None and purchase.branch_id != scoped_branch_id:
        return render_template("errors/403.html"), 403

    try:
        with atomic_transaction("purchase_cancel"):
            PurchaseService.cancel_purchase(purchase)
        LoggingCore.log_audit("cancel", "purchases", purchase.id)
        flash(gettext("✅ تم إلغاء فاتورة الشراء بنجاح!"), "success")
    except ValueError as e:
        refuse(e, context=f"purchase cancel {record_id}", category=ErrorCategory.BUSINESS)
    except Exception as e:
        refuse(e, context=f"purchase cancel {record_id}")

    return redirect(url_for("purchases.view", id=record_id))


@purchases_bp.route("/<int:id>/return", methods=["GET", "POST"])
@login_required
@permission_required("manage_purchases")
def purchase_return(**kwargs):
    """إنشاء مرتجع مشتريات"""
    record_id = kwargs.pop("id")
    purchase = tenant_get_or_404(Purchase, record_id)
    from utils.decorators import branch_scope_id

    scoped_branch_id = branch_scope_id()
    if scoped_branch_id is not None and purchase.branch_id != scoped_branch_id:
        return render_template("errors/403.html"), 403

    if purchase.status in ("draft", "cancelled"):
        flash(
            gettext("❌ لا يمكن عمل مرتجع لفاتورة شراء في حالة مسودة أو ملغاة"),
            "danger",
        )
        return redirect(url_for("purchases.view", id=record_id))

    if request.method == "POST":
        if request.is_json:
            lines_data = (request.get_json(silent=True) or {}).get("lines", [])
        else:
            # purchases/return.html posts ``line_ids`` and one
            # ``return_qty_<line id>`` per checked row. Translate that into the
            # line dict shape PurchaseService.create_purchase_return expects,
            # sourcing product/cost from the original purchase lines.
            source_lines = {line.id: line for line in purchase.lines}
            lines_data = []
            for raw_id in request.form.getlist("line_ids"):
                try:
                    line_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                source_line = source_lines.get(line_id)
                if source_line is None:
                    continue
                try:
                    quantity = _dec(
                        request.form.get(f"return_qty_{line_id}"),
                        f"return_qty_{line_id}",
                    )
                except ValueError:
                    quantity = Decimal("0")
                lines_data.append(
                    {
                        "purchase_line_id": line_id,
                        "product_id": source_line.product_id,
                        "quantity": quantity,
                        "unit_cost": source_line.unit_cost,
                        "reason": request.form.get(f"return_reason_{line_id}", ""),
                    }
                )

        def _positive_return_qty(entry):
            try:
                return Decimal(str((entry or {}).get("quantity") or 0)) > 0
            except (InvalidOperation, TypeError, ValueError, AttributeError):
                return False

        # Keep accepting the old ``lines`` form field for clients that still
        # post it; the service rejects anything that is not a line dict, so
        # this cannot create a half-written return.
        if not request.form.getlist("line_ids") and not request.is_json:
            lines_data = request.form.getlist("lines")
        lines_data = [entry for entry in lines_data if not isinstance(entry, dict) or _positive_return_qty(entry)]
        reason = request.form.get("reason", "")
        notes = request.form.get("notes", "")

        if not lines_data:
            flash(gettext("❌ يجب تحديد منتج واحد على الأقل للإرجاع"), "danger")
            return redirect(url_for("purchases.purchase_return", id=record_id))

        try:
            with atomic_transaction("purchase_return"):
                result = PurchaseService.create_purchase_return(
                    purchase,
                    current_user,
                    lines_data,
                    reason=reason,
                    notes=notes,
                )
            flash(
                gettext(f"✅ تم إنشاء مرتجع المشتريات رقم {result.return_number} بنجاح!"),
                "success",
            )
            return redirect(url_for("purchases.view", id=record_id))
        except ValueError as e:
            refuse(e, context=f"purchase return {record_id}", category=ErrorCategory.BUSINESS)
        except Exception as e:
            refuse(e, context=f"purchase return {record_id}")

    tid = get_active_tenant_id(current_user)
    returns, return_lines = PurchaseService.get_returns_with_lines(purchase.id, tenant_id=tid)
    return render_template(
        "purchases/return.html",
        purchase=purchase,
        returns=returns,
        return_lines=return_lines,
    )


@purchases_bp.route("/api/calculate-totals", methods=["POST"])
@login_required
@permission_required("manage_purchases")
def api_calculate_purchase_totals():
    """API لحساب إجماليات فاتورة المشتريات - Backend Calculation"""
    try:
        data = request.get_json(silent=True)
        if not data:
            return error_response(message="No data provided", status_code=400)

        lines = data.get("lines", [])
        # None = not specified → country/tenant default in normalize_tax_rate.
        try:
            tax_rate = _dec(data.get("tax_rate"), "tax_rate", default=None)
            discount_amount = _dec(data.get("discount_amount"), "discount_amount")
        except ValueError as exc:
            return error_response(message=str(exc), status_code=400)
        from utils.tax_settings import normalize_tax_rate

        # Name the tenant explicitly - see the same fix in routes/sales.py. Omitting
        # it resolves through Tenant.get_current() rather than the row, so a tenant
        # with VAT on still read as tax-disabled and the form showed zero tax.
        # Wrapped because the tenant is a *display* concern here: if it cannot be
        # resolved the helper should fall back to its own default rather than turn
        # the whole basket calculation into a 500.
        try:
            tax_rate = normalize_tax_rate(tax_rate, get_active_tenant_id(current_user))
        except (LookupError, AttributeError, TypeError, ValueError):
            tax_rate = normalize_tax_rate(tax_rate)

        # Single pass over the lines — totals feed both the landed-cost
        # import levy and the mixed-category tax split.
        line_records = []
        for line in lines:
            try:
                qty = Decimal(str(line.get("quantity", 0)))
                cost = Decimal(str(line.get("unit_cost", 0)))
                discount_percent = Decimal(str(line.get("discount_percent", 0)))
                if qty <= 0 or cost <= 0:
                    continue
                line_records.append(
                    {
                        "quantity": qty,
                        "unit_cost": cost,
                        "discount_percent": discount_percent,
                        "line_total": qty * cost * (Decimal("1") - discount_percent / Decimal("100")),
                        "product_id": line.get("product_id"),
                    }
                )
            except (ValueError, TypeError, KeyError, InvalidOperation):
                current_app.logger.debug("Skipping invalid purchase line: %r", line, exc_info=True)
                continue
        subtotal = sum((record["line_total"] for record in line_records), Decimal("0"))

        # One query fetches everything the lines need from products.
        product_ids = [record["product_id"] for record in line_records if record["product_id"]]
        excise_categories: dict[int, str] = {}
        tax_category_map: dict[int, str] = {}
        if product_ids:
            rows = (
                db.session.query(Product.id, Product.excise_category, Product.tax_category)
                .filter(Product.id.in_(product_ids))
                .all()
            )
            excise_categories = {int(row.id): (row.excise_category or "") for row in rows}
            tax_category_map = {int(row.id): (row.tax_category or "standard") for row in rows}

        preview_lines = [
            {
                "line_total": record["line_total"],
                "tax_category": tax_category_map.get(int(record["product_id"]), "standard")
                if record["product_id"]
                else "standard",
            }
            for record in line_records
        ]

        is_import = bool(data.get("is_import", False))
        try:
            freight = _dec(data.get("freight"), "freight")
            insurance = _dec(data.get("insurance"), "insurance")
            customs_duty = _dec(data.get("customs_duty"), "customs_duty", default=None)
            excise_amount = _dec(data.get("excise_amount"), "excise_amount", default=None)
            other_landed_cost = _dec(data.get("other_landed_cost"), "other_landed_cost")
        except ValueError as exc:
            return error_response(message=str(exc), status_code=400)
        from models import Tenant as _Tenant

        _tenant_row = (
            db.session.get(_Tenant, int(get_active_tenant_id(current_user)))
            if get_active_tenant_id(current_user)
            else None
        )
        import_duties_enabled = (
            bool(getattr(_tenant_row, "enable_import_duties", True)) if _tenant_row is not None else True
        )
        if is_import and import_duties_enabled:
            from services.purchase_service import compute_import_levy_defaults
            from utils.tax_settings import vat_country

            line_inputs = [
                (
                    record["quantity"],
                    record["unit_cost"],
                    record["discount_percent"],
                    excise_categories.get(int(record["product_id"]) or 0) if record["product_id"] else None,
                )
                for record in line_records
            ]
            customs_duty, excise_amount = compute_import_levy_defaults(
                line_inputs,
                country=vat_country(get_active_tenant_id(current_user)),
                customs_duty=customs_duty,
                excise_amount=excise_amount,
            )
        else:
            customs_duty = customs_duty or Decimal("0")
            excise_amount = excise_amount or Decimal("0")
        landed_total = freight + insurance + customs_duty + excise_amount + other_landed_cost

        prices_include_vat = bool(data.get("prices_include_vat", False))
        # Match the posted model (Purchase.calculate_totals): the shared
        # mixed-category helper computes tax on the same base the books use.
        from utils.tax_categories import compute_amounts

        taxable_amount, tax_amount, total_before_landed, _after_discount = compute_amounts(
            preview_lines,
            tax_rate=tax_rate,
            discount_amount=discount_amount,
            prices_include_vat=prices_include_vat,
            tenant_id=get_active_tenant_id(current_user),
        )
        total = (total_before_landed + landed_total).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        taxable_amount = taxable_amount.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        subtotal = subtotal.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        tax_amount = tax_amount.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

        positive_lines = 0
        for line in lines:
            try:
                if Decimal(str(line.get("quantity", 0))) > 0:
                    positive_lines += 1
            except (ValueError, TypeError, InvalidOperation):
                current_app.logger.debug("Skipping invalid quantity line: %r", line, exc_info=True)
                continue

        return success_response(
            data={
                "subtotal": float(subtotal),
                "tax_rate": float(tax_rate),
                "tax_amount": float(tax_amount),
                "landed_cost": float(landed_total),
                "total": float(total),
                "prices_include_vat": prices_include_vat,
                "line_count": positive_lines,
            }
        )

    except Exception:
        current_app.logger.exception("calculate_purchase_totals failed")
        return error_response(message=gettext("تعذر حساب الإجماليات حالياً"), status_code=500)


def _branch_scope_denies(record):
    """True when a branch-scoped actor may not move this requisition/GRN.

    Procurement records have a nullable branch_id: a row with no branch is
    tenant-wide and stays available to every branch. A row that names a
    branch may only be submitted, approved, rejected or confirmed from inside
    that branch — a manager/branch_manager must not reach another branch's
    document by guessing its id.
    """
    from utils.decorators import branch_scope_id

    scoped_branch_id = branch_scope_id()
    record_branch_id = getattr(record, "branch_id", None)
    if scoped_branch_id is None or record_branch_id is None:
        return False
    try:
        return int(record_branch_id) != int(scoped_branch_id)
    except (TypeError, ValueError):
        return True


# Purchase Requisitions
@purchases_bp.route("/requisitions")
@login_required
@permission_required("purchase_req:create")
def requisitions_list():
    tid = get_active_tenant_id(current_user)
    requisitions = PurchaseService.list_requisitions(tid)
    return render_template("purchasing/requisitions.html", requisitions=requisitions)


@purchases_bp.route("/requisitions/create", methods=["GET", "POST"])
@login_required
@permission_required("purchase_req:create")
def create_requisition():
    if request.method == "POST":
        try:
            from services.procurement_service import ProcurementService

            data = _parse_requisition_form(request.form)
            with atomic_transaction("requisition_create"):
                ProcurementService.create_requisition(data, current_user)
            flash(gettext("تم إنشاء طلب الشراء"), "success")
            return redirect(url_for("purchases.requisitions_list"))
        except (ValueError, KeyError) as e:
            refuse(e, context="requisition create", category=ErrorCategory.VALIDATION)
    tid = get_active_tenant_id(current_user)
    products = PurchaseService.list_active_products(tid)
    return render_template("purchasing/requisitions.html", products=products, creating=True)


@purchases_bp.route("/requisitions/<int:pr_id>/submit", methods=["POST"])
@login_required
@permission_required("purchase_req:create")
def submit_requisition(pr_id):
    from models import PurchaseRequisition
    from services.procurement_service import ProcurementService

    pr = tenant_get_or_404(PurchaseRequisition, pr_id)
    if _branch_scope_denies(pr):
        return render_template("errors/403.html"), 403
    try:
        with atomic_transaction("requisition_submit"):
            ProcurementService.submit_requisition(pr)
        flash(gettext("تم إرسال الطلب"), "success")
    except ValueError as e:
        refuse(e, context="requisition submit", category=ErrorCategory.BUSINESS)
    return redirect(url_for("purchases.requisitions_list"))


@purchases_bp.route("/requisitions/<int:pr_id>/approve", methods=["POST"])
@login_required
@permission_required("purchase_req:approve")
def approve_requisition(pr_id):
    from models import PurchaseRequisition
    from services.procurement_service import ProcurementService

    pr = tenant_get_or_404(PurchaseRequisition, pr_id)
    if _branch_scope_denies(pr):
        return render_template("errors/403.html"), 403
    try:
        with atomic_transaction("requisition_approve"):
            ProcurementService.approve_requisition(pr, current_user)
        flash(gettext("تمت الموافقة على الطلب"), "success")
    except ValueError as e:
        refuse(e, context="requisition approve", category=ErrorCategory.BUSINESS)
    return redirect(url_for("purchases.requisitions_list"))


@purchases_bp.route("/requisitions/<int:pr_id>/reject", methods=["POST"])
@login_required
@permission_required("purchase_req:approve")
def reject_requisition(pr_id):
    from models import PurchaseRequisition
    from services.procurement_service import ProcurementService

    pr = tenant_get_or_404(PurchaseRequisition, pr_id)
    if _branch_scope_denies(pr):
        return render_template("errors/403.html"), 403
    reason = request.form.get("reason", "")
    try:
        with atomic_transaction("requisition_reject"):
            ProcurementService.reject_requisition(pr, current_user, reason)
        flash(gettext("تم رفض الطلب"), "success")
    except ValueError as e:
        refuse(e, context="requisition reject", category=ErrorCategory.BUSINESS)
    return redirect(url_for("purchases.requisitions_list"))


# Purchase Orders (GRN)
@purchases_bp.route("/grn")
@login_required
@permission_required("grn:manage")
def grn_list():
    tid = get_active_tenant_id(current_user)
    receipts = PurchaseService.list_goods_receipts(tid)
    return render_template("purchasing/grn.html", receipts=receipts)


@purchases_bp.route("/grn/create", methods=["GET", "POST"])
@login_required
@permission_required("grn:manage")
def create_grn():
    if request.method == "POST":
        try:
            from services.procurement_service import ProcurementService

            po_id = int(request.form["po_id"])
            data = _parse_grn_form(request.form)
            with atomic_transaction("grn_create"):
                ProcurementService.create_grn(po_id, data, current_user)
            flash(gettext("تم إنشاء إيصال الاستلام"), "success")
            return redirect(url_for("purchases.grn_list"))
        except (ValueError, KeyError) as e:
            refuse(e, context="goods receipt create", category=ErrorCategory.VALIDATION)
    tid = get_active_tenant_id(current_user)
    pos = PurchaseService.list_receivable_purchase_orders(tid)
    # The GRN form used to ask the operator for a raw internal line id. Give
    # the template the product/ordered/received/remaining facts for every PO
    # so it can render a named dropdown instead.
    po_lines = {
        po.id: [
            {
                "id": line.id,
                "product": (line.product.name if line.product else f"#{line.product_id}"),
                "ordered": float(line.quantity or 0),
                "received": float(line.received_quantity or 0),
                "remaining": max(
                    float(line.quantity or 0) - float(line.received_quantity or 0),
                    0.0,
                ),
            }
            for line in po.lines
        ]
        for po in pos
    }
    return render_template("purchasing/grn.html", pos=pos, po_lines=po_lines, creating=True)


@purchases_bp.route("/grn/<int:grn_id>/confirm", methods=["POST"])
@login_required
@permission_required("grn:manage")
def confirm_grn(grn_id):
    from models import GoodsReceipt
    from services.procurement_service import ProcurementService

    grn = tenant_get_or_404(GoodsReceipt, grn_id)
    if _branch_scope_denies(grn):
        return render_template("errors/403.html"), 403
    try:
        with atomic_transaction("grn_confirm"):
            ProcurementService.confirm_grn(grn)
        flash(gettext("تم تأكيد الاستلام"), "success")
    except ValueError as e:
        refuse(e, context="goods receipt confirm", category=ErrorCategory.BUSINESS)
    return redirect(url_for("purchases.grn_list"))


# 3-Way Match
@purchases_bp.route("/match/<int:po_id>")
@login_required
@permission_required("grn:manage")
def match_view(po_id):
    from services.procurement_service import ProcurementService

    invoice_amount = request.args.get("invoice_amount", "0")
    try:
        result = ProcurementService.three_way_match(po_id, invoice_amount)
    except ValueError as e:
        refuse(e, context="three-way match", category=ErrorCategory.BUSINESS)
        result = None
    return render_template("purchasing/match.html", result=result, po_id=po_id)


def _parse_requisition_form(form):
    lines = []
    # Rows are numbered by insertion order and are never renumbered when one
    # is removed, so a gap must not truncate the rest of the form.
    for idx in range(500):
        pid = form.get(f"line_{idx}_product_id")
        if not pid:
            continue
        qty = form.get(f"line_{idx}_quantity")
        lines.append(
            {
                "product_id": pid,
                "quantity": qty or "0",
                "unit_cost_estimate": form.get(f"line_{idx}_unit_cost", "0"),
                "notes": form.get(f"line_{idx}_notes", ""),
            }
        )
    return {
        "department_id": form.get("department_id"),
        "branch_id": form.get("branch_id"),
        "needed_by_date": form.get("needed_by_date"),
        "priority": form.get("priority", "normal"),
        "justification": form.get("justification"),
        "notes": form.get("notes"),
        "lines": lines,
    }


def _parse_grn_form(form):
    lines = []
    idx = 0
    while True:
        plid = form.get(f"line_{idx}_po_line_id")
        rq = form.get(f"line_{idx}_received_quantity")
        if plid is None or plid == "":
            break
        lines.append(
            {
                "po_line_id": plid,
                "received_quantity": rq or "0",
                "condition": form.get(f"line_{idx}_condition", "acceptable"),
                "notes": form.get(f"line_{idx}_notes", ""),
            }
        )
        idx += 1
    return {"notes": form.get("notes"), "lines": lines}
