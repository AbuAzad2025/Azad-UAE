from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import current_app
from flask_babel import gettext

from extensions import db
from models import (
    Product,
    Purchase,
    PurchaseLine,
    PurchaseReturn,
    PurchaseReturnLine,
    Supplier,
    Tenant,
)
from services.exchange_rate_service import ExchangeRateService
from services.gl_posting import post_or_fail
from services.gl_service import GLService
from services.logging_core import LoggingCore
from services.stock_service import StockService, _safe_for_update
from utils.branching import ensure_warehouse_access
from utils.currency_utils import get_system_default_currency, resolve_default_currency
from utils.field_validators import validate_currency_code
from utils.gl_reference_types import GLRef
from utils.helpers import generate_number
from utils.tax_settings import normalize_tax_rate, should_post_vat_gl
from utils.tenanting import get_active_tenant_id


def resolve_tenant_base_currency(tenant_id=None, tenant=None):
    from utils.currency_utils import resolve_tenant_base_currency as _resolve

    return _resolve(tenant_id=tenant_id, tenant=tenant)


def compute_import_levy_defaults(line_inputs, *, country, customs_duty, excise_amount):
    """Statutory customs/excise defaults for one purchase's lines.

    ``line_inputs`` is a list of ``(quantity, unit_cost, discount_percent,
    excise_category)`` tuples — callers resolve the excise category per line
    (one indexed query) instead of re-parsing the raw form payload here, so the
    HTML route and the basket-preview API share one implementation.

    Returns ``(customs_duty, excise_amount)`` quantized to 3dp. ``None`` inputs
    mean "not specified" and get the statutory default; explicit values win.
    The excise base follows the FTA/ZATCA import rule: customs value (CIF)
    plus the customs duty payable on the same entry. Excise is an import-time
    levy — this helper is only meaningful when the purchase is an import.
    """
    from decimal import ROUND_HALF_UP, Decimal

    from utils.country_tax import customs_rate_for_country, excise_rate_for_country

    goods = Decimal("0")
    per_line: list[tuple[str, Decimal]] = []
    for quantity, unit_cost, discount_percent, excise_category in line_inputs:
        qty = Decimal(str(quantity or 0))
        cost = Decimal(str(unit_cost or 0))
        disc = Decimal(str(discount_percent or 0))
        if qty <= 0 or cost < 0:
            continue
        value = qty * cost * (Decimal("1") - disc / Decimal("100"))
        goods += value
        per_line.append(((excise_category or "").strip().lower(), value))

    default_customs_rate = customs_rate_for_country(country) or Decimal("0")
    if customs_duty is None:
        customs_duty = (goods * default_customs_rate / Decimal("100")).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_UP
        )
    # Excise is charged on CIF + the customs duty ACTUALLY payable on the
    # entry. An explicit duty (e.g. 0 under a trade agreement) must not be
    # replaced by the statutory default in the excise base.
    effective_customs_rate = (customs_duty / goods * Decimal("100")) if goods > 0 else Decimal("0")
    if excise_amount is None:
        total = Decimal("0")
        for category, value in per_line:
            if not category:
                continue
            rate = excise_rate_for_country(country, category)
            if not rate:
                continue
            base = value + (value * effective_customs_rate / Decimal("100"))
            total += base * rate / Decimal("100")
        excise_amount = total.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return customs_duty, excise_amount


class PurchaseService:
    @classmethod
    def resolve_tenant_base_currency(cls, tenant_id=None, tenant=None):
        import services.purchase_service as _ps

        return _ps.resolve_tenant_base_currency(tenant_id=tenant_id, tenant=tenant)

    @staticmethod
    def create_purchase(
        user,
        supplier_data,
        lines_data,
        warehouse_id=None,
        currency=None,
        user_exchange_rate=None,
        discount_amount=0,
        tax_rate=None,
        notes=None,
        freight=0,
        insurance=0,
        customs_duty=None,
        excise_amount=None,
        other_landed_cost=0,
        is_import=False,
    ):
        """
        Create a new purchase invoice with stock update and GL entries.

        Args:
            user: Current user object (creator)
            supplier_data: Dict containing supplier_id or name/phone/email
            lines_data: List of dicts [{'product_id': int, 'quantity': float, 'unit_cost': float, 'discount_percent': float}]
            warehouse_id: ID of the warehouse to add stock to
            currency: Currency code (default: tenant base currency)
            user_exchange_rate: Optional manual exchange rate
            discount_amount: Total discount amount
            tax_rate: Tax percentage, or None for the tenant/country statutory default
            notes: Optional notes
            freight: Freight/shipping cost (in purchase currency)
            insurance: Insurance cost (in purchase currency)
            customs_duty: Customs/duty cost (in purchase currency). None means
                "not specified": when ``is_import`` is set the statutory
                default rate of the tenant's country is applied instead.
            excise_amount: Import-time excise (AE/KSA) — None computes the
                statutory amount from the excise categories of the imported
                products at the country's rates when ``is_import`` is set.
            other_landed_cost: Other landed costs (in purchase currency)
            is_import: Set by the purchases form's "imported?" checkbox —
                drives the customs/excise statutory default. Explicitly
                provided values always win over the defaults, and a domestic
                purchase is untouched.

        Returns:
            Purchase object
        """
        if not currency:
            try:
                active_tid = get_active_tenant_id()
                currency = resolve_default_currency(Tenant.query.get(active_tid) if active_tid else None)
            except Exception:
                current_app.logger.warning("Tenant currency resolution failed; using system default", exc_info=True)
                currency = get_system_default_currency()
        currency = (currency or "").strip() or get_system_default_currency()
        currency = validate_currency_code(currency)
        # Validate Warehouse
        if not warehouse_id:
            raise ValueError(gettext("⚠️ يجب اختيار المستودع الذي ستُضاف إليه البضاعة."))

        warehouse = ensure_warehouse_access(warehouse_id, user=user)

        # Validate Supplier
        supplier_id = supplier_data.get("supplier_id")
        supplier_name = supplier_data.get("supplier_name")

        supplier = None
        if supplier_id:
            # Validate supplier belongs to the same tenant as the warehouse
            supplier = Supplier.query.filter_by(id=supplier_id, tenant_id=warehouse.tenant_id).first()
            if not supplier:
                raise ValueError(gettext("⚠️ المورد المحدد غير موجود أو لا ينتمي لنفس الشركة."))
            supplier_name = supplier.name
            supplier_data["phone"] = supplier.phone or ""
            supplier_data["email"] = supplier.email or ""

        if not supplier_name:
            raise ValueError(gettext("⚠️ يجب إدخال اسم المورد."))

        if not lines_data:
            raise ValueError(gettext("⚠️ يجب إضافة منتج واحد على الأقل للفاتورة."))

        has_valid_line = False
        for line_data in lines_data:
            product_id = line_data.get("product_id")
            quantity = Decimal(str(line_data.get("quantity") or 0))
            unit_cost = Decimal(str(line_data.get("unit_cost") or 0))
            if product_id and quantity > 0 and unit_cost >= 0:
                has_valid_line = True
                break
        if not has_valid_line:
            raise ValueError(gettext("⚠️ يجب إضافة منتج واحد على الأقل للفاتورة."))

        # Resolve tenant from warehouse (validated above) or active context
        tenant_id = (
            get_active_tenant_id(user)
            or (user.tenant_id if user is not None else None)
            or (warehouse.tenant_id if warehouse is not None else None)
        )

        # Generate Number
        purchase_branch_id = warehouse.branch_id or user.branch_id
        if purchase_branch_id is None and tenant_id is not None:
            # Mirror the sale path: a branchless warehouse leaves the document
            # outside the branch dimension while the tenant has an operating
            # branch, so branch reports and the trial balance cannot reconcile
            # per branch. Fall back to the tenant's main branch.
            from models import Branch

            main_branch = (
                Branch.query.filter_by(tenant_id=int(tenant_id), is_main=True, is_active=True).first()
                or Branch.query.filter_by(tenant_id=int(tenant_id), is_active=True).first()
            )
            if main_branch is not None:
                purchase_branch_id = main_branch.id
        purchase_number = generate_number(
            "P", Purchase, "purchase_number", branch_id=purchase_branch_id, tenant_id=tenant_id
        )

        from utils.tax_settings import get_prices_include_vat

        prices_include_vat = get_prices_include_vat(tenant_id=tenant_id, branch_id=purchase_branch_id)

        base_currency = PurchaseService.resolve_tenant_base_currency(tenant_id=tenant_id)
        rate_info = ExchangeRateService.resolve_exchange_rate_for_transaction(
            currency,
            base_currency,
            user_rate=user_exchange_rate,
            tenant_id=tenant_id,
        )
        if rate_info.get("rate_mode") == "needs_input":
            raise ValueError(
                gettext(
                    "⚠️ سعر الصرف غير متوفر.\n"
                    "💡 اذهب إلى إعدادات المالك ← أسعار الصرف ← أدخل سعر يدوي، "
                    'أو أدخل سعراً في حقل "سعر الصرف".'
                )
            )
        exchange_rate = Decimal(str(rate_info["rate"]))

        # Import-time statutory levies — computed here because the goods value
        # is only known from lines_data, and the Purchase header needs it at
        # construction time. Explicitly provided values always win. The
        # tenant's enable_import_duties switch turns the automatic statutory
        # defaulting off entirely (explicit inputs still win).
        tenant_row = db.session.get(Tenant, int(tenant_id)) if tenant_id is not None else None
        import_duties_enabled = (
            bool(getattr(tenant_row, "enable_import_duties", True)) if tenant_row is not None else True
        )
        if is_import and import_duties_enabled:
            from utils.tax_settings import vat_country

            country = vat_country(tenant_id)
            product_ids = [line_data.get("product_id") for line_data in lines_data if line_data.get("product_id")]
            categories: dict[int, str] = {}
            if product_ids:
                rows = db.session.query(Product.id, Product.excise_category).filter(Product.id.in_(product_ids)).all()
                categories = {int(row.id): (row.excise_category or "") for row in rows}
            line_inputs = [
                (
                    line_data.get("quantity"),
                    line_data.get("unit_cost"),
                    line_data.get("discount_percent"),
                    categories.get(int(line_data["product_id"])) if line_data.get("product_id") else None,
                )
                for line_data in lines_data
            ]
            customs_duty, excise_amount = compute_import_levy_defaults(
                line_inputs, country=country, customs_duty=customs_duty, excise_amount=excise_amount
            )
        else:
            if customs_duty is None:
                customs_duty = Decimal("0")
            if excise_amount is None:
                excise_amount = Decimal("0")

        # Create Purchase Header
        effective_tax_rate = normalize_tax_rate(tax_rate, tenant_id)
        purchase = Purchase(
            tenant_id=tenant_id,
            purchase_number=purchase_number,
            supplier_id=supplier_id,
            warehouse_id=warehouse_id,
            branch_id=purchase_branch_id,
            supplier_name=supplier_name,
            supplier_phone=supplier_data.get("phone"),
            supplier_email=supplier_data.get("email"),
            currency=currency,
            exchange_rate=exchange_rate,
            discount_amount=Decimal(str(discount_amount or 0)),
            tax_rate=effective_tax_rate,
            prices_include_vat=prices_include_vat,
            notes=notes,
            user_id=user.id,
            subtotal=Decimal("0"),
            tax_amount=Decimal("0"),
            total_amount=Decimal("0"),
            amount=Decimal("0"),
            amount_aed=Decimal("0"),
            freight=Decimal(str(freight or 0)),
            insurance=Decimal(str(insurance or 0)),
            customs_duty=Decimal(str(customs_duty or 0)),
            excise_amount=Decimal(str(excise_amount or 0)),
            other_landed_cost=Decimal(str(other_landed_cost or 0)),
        )

        db.session.add(purchase)
        db.session.flush()

        subtotal = Decimal("0")
        lines_added = 0

        for line_data in lines_data:
            product_id = line_data.get("product_id")
            quantity = Decimal(str(line_data.get("quantity") or 0))
            unit_cost = Decimal(str(line_data.get("unit_cost") or 0))
            discount_percent = Decimal(str(line_data.get("discount_percent") or 0))

            if product_id and quantity > 0 and unit_cost >= 0:
                product = db.session.get(Product, product_id)
                if product:
                    line = PurchaseLine(
                        tenant_id=tenant_id,
                        purchase_id=purchase.id,
                        product_id=product_id,
                        quantity=quantity,
                        unit_cost=unit_cost,
                        discount_percent=discount_percent,
                        tax_category=((getattr(product, "tax_category", None) or "standard").strip().lower()),
                    )

                    # Calculate line totals
                    line_subtotal = quantity * unit_cost
                    line_discount = line_subtotal * (discount_percent / Decimal("100"))
                    line_total = line_subtotal - line_discount

                    line.line_total = line_total
                    db.session.add(line)
                    db.session.flush()
                    subtotal += line_total
                    lines_added += 1
                    if getattr(product, "has_serial_number", False):
                        from utils.serial_helpers import (
                            extract_serials,
                            validate_serials,
                        )

                        clean_serials = extract_serials(line_data)
                        validate_serials(
                            clean_serials,
                            product.name,
                            int(Decimal(str(line_data.get("quantity", 0)))),
                        )

                        from models.product_serial import ProductSerial

                        existing_serials = ProductSerial.query.filter(
                            ProductSerial.tenant_id == tenant_id,
                            ProductSerial.serial_number.in_(clean_serials),
                        ).count()
                        if existing_serials > 0:
                            raise ValueError(gettext(f'⚠️ بعض الأرقام التسلسلية موجودة مسبقاً للمنتج "{product.name}".'))

                        for sn in clean_serials:
                            serial_obj = ProductSerial(
                                tenant_id=tenant_id,
                                product_id=product_id,
                                serial_number=sn,
                                status="available",
                                warehouse_id=warehouse_id,
                                purchase_line_id=line.id,
                            )
                            if getattr(product, "warranty_days", 0) > 0:
                                from datetime import datetime, timedelta

                                serial_obj.warranty_start_date = datetime.now()
                                serial_obj.warranty_end_date = datetime.now() + timedelta(
                                    days=int(product.warranty_days)
                                )
                            db.session.add(serial_obj)

        if lines_added == 0:
            current_app.logger.warning(
                "Purchase creation rolled back: no lines added for purchase %s",
                purchase.purchase_number,
            )
            raise ValueError(gettext("⚠️ يجب إضافة منتج واحد على الأقل للفاتورة."))

        purchase.subtotal = subtotal
        purchase.calculate_totals()

        total_landed = purchase.total_landed_cost
        if total_landed > 0 and purchase.subtotal > 0:
            for line in purchase.lines:
                if line.line_total and line.line_total > 0:
                    ratio = line.line_total / purchase.subtotal
                    line.landed_cost = (total_landed * ratio).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

        db.session.flush()

        # Stock Update (uses landed_unit_cost for WAC when MWAC is enabled)
        StockService.process_purchase_lines(purchase, warehouse_id)

        # GL Entries
        GLService.ensure_core_accounts(tenant_id=tenant_id)

        capitalize_landed = current_app.config.get("ENABLE_LANDED_COST_CAPITALIZATION", True)

        # Inventory debit should be VAT-exclusive (taxable_amount) plus landed costs if capitalized
        inventory_debit = purchase.taxable_amount or Decimal("0")
        if capitalize_landed:
            inventory_debit += total_landed
        if inventory_debit < Decimal("0"):
            inventory_debit = Decimal("0")

        total_payable = purchase.total_amount

        # Budget enforcement check
        from services.budget_enforcement import check_budget_for_account

        inventory_account = GLService.get_account_code_for_concept(
            "INVENTORY_ASSET", tenant_id=tenant_id, branch_id=purchase_branch_id
        )
        budget_check = check_budget_for_account(
            tenant_id=tenant_id,
            account_code=inventory_account,
            amount=inventory_debit,
            branch_id=purchase_branch_id,
        )
        if budget_check and not budget_check.get("allowed", True):
            raise ValueError(gettext(budget_check["message"]))

        ap_account = GLService.get_account_code_for_concept("AP", tenant_id=tenant_id, branch_id=purchase_branch_id)
        lines = [
            {
                "account": inventory_account,
                "concept_code": "INVENTORY_ASSET",
                "debit": inventory_debit,
                "description": gettext(f"شراء بضاعة {purchase.purchase_number}"),
                "warehouse_id": warehouse.id,
            },
            {
                "account": ap_account,
                "concept_code": "AP",
                "credit": total_payable,
                "description": gettext(f"ذمم دائنة - مورد: {purchase.supplier_name}"),
            },
        ]

        # Excise is an import tax, not part of the shelf cost: total_landed_cost
        # excludes it, but the AP credit above includes it. Debit the duty
        # unconditionally, whatever the landed-cost capitalisation setting.
        if purchase.excise_amount > 0:
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "EXCISE_DUTY", tenant_id=tenant_id, branch_id=purchase_branch_id
                    ),
                    "concept_code": "EXCISE_DUTY",
                    "debit": purchase.excise_amount,
                    "description": gettext(f"رسوم انتقائية - {purchase.purchase_number}"),
                }
            )

        # إذا كانت التكاليف الإضافية لا تُرسمل، فترحيلها إلى حساباتها المناسبة
        if not capitalize_landed and total_landed > 0:
            if purchase.freight > 0:
                lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "FREIGHT_IN", tenant_id=tenant_id, branch_id=purchase_branch_id
                        ),
                        "concept_code": "FREIGHT_IN",
                        "debit": purchase.freight,
                        "description": gettext(f"أجور شحن - {purchase.purchase_number}"),
                    }
                )
            if purchase.customs_duty > 0:
                lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "CUSTOMS_DUTY", tenant_id=tenant_id, branch_id=purchase_branch_id
                        ),
                        "concept_code": "CUSTOMS_DUTY",
                        "debit": purchase.customs_duty,
                        "description": gettext(f"رسوم جمركية - {purchase.purchase_number}"),
                    }
                )
            if purchase.insurance > 0:
                lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "INSURANCE_IN", tenant_id=tenant_id, branch_id=purchase_branch_id
                        ),
                        "concept_code": "INSURANCE_IN",
                        "explicit_account_allowed": True,
                        "debit": purchase.insurance,
                        "description": gettext(f"تأمين شحن - {purchase.purchase_number}"),
                    }
                )
            if purchase.other_landed_cost > 0:
                lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "MISC_EXPENSE", tenant_id=tenant_id, branch_id=purchase_branch_id
                        ),
                        "concept_code": "MISC_EXPENSE",
                        "explicit_account_allowed": True,
                        "debit": purchase.other_landed_cost,
                        "description": gettext(f"تكاليف إضافية أخرى - {purchase.purchase_number}"),
                    }
                )

        if purchase.tax_amount > 0 and should_post_vat_gl(tenant_id):
            lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "VAT_INPUT", tenant_id=tenant_id, branch_id=purchase_branch_id
                    ),
                    "concept_code": "VAT_INPUT",
                    "debit": purchase.tax_amount,
                    "description": gettext(f"ضريبة مدخلات (شراء) {purchase.purchase_number}"),
                }
            )

        post_or_fail(
            lines,
            description=f"Purchase {purchase.purchase_number}",
            reference_type=GLRef.PURCHASE,
            reference_id=purchase.id,
            currency=purchase.currency,
            exchange_rate=purchase.exchange_rate,
            branch_id=purchase.branch_id,
            tenant_id=tenant_id,
        )

        if supplier:
            # No swallow. post_or_fail has already written the purchase and
            # its GL entry in this transaction (it does not commit - the caller
            # owns the boundary); a failure here used to be logged as a warning
            # and the purchase then committed anyway while the AP sub-ledger
            # (supplier total_purchases_aed / total_paid_aed) stayed short
            # permanently, corrupting every AP ageing report. Let it propagate
            # so the caller's transaction rolls the whole purchase back.
            from decimal import Decimal as _D

            supplier.apply_purchase(_D(str(purchase.amount_aed or 0)))

        db.session.flush()
        LoggingCore.log_audit("create", "purchases", purchase.id)

        return purchase

    @staticmethod
    def cancel_purchase(purchase):
        """إلغاء فاتورة شراء - عكس القيد المحاسبي والمخزون ورصيد المورد."""
        if purchase.status == "cancelled":
            raise ValueError(gettext("فاتورة الشراء ملغاة بالفعل"))

        from models import PurchaseReturn

        # A confirmed return already reduced inventory, AP and the supplier.
        # Reversing the full original purchase on top of it double-reverses
        # everything. Cancel the returns first, or net them explicitly.
        if PurchaseReturn.query.filter_by(purchase_id=purchase.id, tenant_id=purchase.tenant_id).first():
            raise ValueError(gettext("لا يمكن إلغاء مشترى له مرتجعات. ألغِ المرتجعات أولاً."))

        from models import Payment

        direct_paid = (
            db.session.query(db.func.sum(Payment.amount_aed))
            .filter(
                Payment.purchase_id == purchase.id,
                Payment.tenant_id == purchase.tenant_id,
                Payment.direction == "outgoing",
                Payment.payment_confirmed,
            )
            .scalar()
        )
        if direct_paid and Decimal(str(direct_paid)) > 0:
            raise ValueError(gettext("لا يمكن إلغاء فاتورة شراء لها مدفوعات مؤكدة. قم بإلغاء المدفوعات أولاً."))

        supplier = purchase.supplier
        amount_aed = Decimal(str(purchase.amount_aed or 0))

        if supplier:
            supplier.total_purchases_aed = max(
                (supplier.total_purchases_aed or Decimal("0")) - amount_aed,
                Decimal("0"),
            )

        from models.stock_movement import StockMovement

        has_stock = (
            StockMovement.query.filter_by(
                reference_type=GLRef.PURCHASE,
                reference_id=purchase.id,
            ).first()
            is not None
        )

        if has_stock:
            StockService.reverse_purchase(purchase)

            GLService.reverse_entry(
                reference_type=GLRef.PURCHASE,
                reference_id=purchase.id,
                description=f"Reverse Purchase {purchase.purchase_number} (Cancelled)",
                tenant_id=(purchase.tenant_id if purchase is not None else None),
            )

        purchase.status = "cancelled"

        try:
            db.session.flush()
        except Exception:
            current_app.logger.exception("Purchase cancel flush failed for %s", purchase.purchase_number)
            raise

        LoggingCore.log_audit("cancel", "purchases", purchase.id)

    @staticmethod
    def create_purchase_return(purchase, user, lines_data, reason=None, notes=None):
        """إنشاء مرتجع مشتريات - عكس المخزون والقيد المحاسبي ورصيد المورد."""
        from decimal import Decimal as _D

        from models.product_serial import ProductSerial

        if purchase.status == "cancelled":
            raise ValueError(gettext("لا يمكن عمل مرتجع لفاتورة شراء ملغاة"))

        if not lines_data:
            raise ValueError(gettext("يجب إرجاع منتج واحد على الأقل"))

        tenant_id = purchase.tenant_id if purchase is not None else None
        warehouse_id = getattr(purchase, "warehouse_id", None)
        branch_id = purchase.branch_id if purchase is not None else None

        capitalized = current_app.config.get("ENABLE_LANDED_COST_CAPITALIZATION", True)
        mwac = current_app.config.get("ENABLE_MWAC", False)

        return_number = generate_number("PR", PurchaseReturn, "return_number", branch_id=branch_id, tenant_id=tenant_id)

        purchase_return = PurchaseReturn(
            tenant_id=tenant_id,
            return_number=return_number,
            purchase_id=purchase.id,
            supplier_id=purchase.supplier_id,
            warehouse_id=warehouse_id,
            branch_id=branch_id,
            currency=purchase.currency,
            exchange_rate=purchase.exchange_rate,
            reason=reason,
            notes=notes,
            processed_by=user.id,
        )
        db.session.add(purchase_return)
        db.session.flush()

        subtotal = _D("0")
        tax_amount = _D("0")

        for line_data in lines_data:
            purchase_line_id = line_data.get("purchase_line_id")
            product_id = line_data.get("product_id")
            quantity = _D(str(line_data.get("quantity") or 0))
            unit_cost = _D(str(line_data.get("unit_cost") or 0))
            return_reason = line_data.get("reason", "")

            if quantity <= 0:
                continue

            # The source line's line_total is already net of its discount.
            # Using quantity * unit_cost here ignores the discount and makes
            # the return credit more AP/VAT/inventory than the purchase ever
            # booked. Pro-rate the original net line instead.
            source_line = (
                next(
                    (line for line in purchase.lines if line.id == purchase_line_id),
                    None,
                )
                if purchase_line_id
                else None
            )
            source_qty = getattr(source_line, "quantity", None) if source_line else None
            source_net = getattr(source_line, "line_total", None) if source_line else None
            source_qty_dec = None
            source_net_dec = None
            try:
                source_qty_dec = _D(str(source_qty))
                source_net_dec = _D(str(source_net))
            except (InvalidOperation, TypeError, ValueError):
                pass
            if source_qty_dec is not None and source_net_dec is not None and source_qty_dec > 0:
                ratio = quantity / source_qty_dec
                line_total = (source_net_dec * ratio).quantize(_D("0.001"), rounding=ROUND_HALF_UP)
            else:
                line_total = (quantity * unit_cost).quantize(_D("0.001"), rounding=ROUND_HALF_UP)
            subtotal += line_total

            return_line = PurchaseReturnLine(
                tenant_id=tenant_id,
                return_id=purchase_return.id,
                purchase_line_id=purchase_line_id,
                product_id=product_id,
                quantity=quantity,
                unit_cost=unit_cost,
                line_total=line_total,
                reason=return_reason,
            )
            db.session.add(return_line)
            db.session.flush()

            # إعادة تعيين الأرقام التسلسلية إذا كانت موجودة
            serials = (
                ProductSerial.query.filter_by(
                    tenant_id=tenant_id,
                    product_id=product_id,
                    warehouse_id=warehouse_id,
                    purchase_line_id=purchase_line_id,
                    status="available",
                )
                .limit(int(quantity))
                .all()
            )
            for serial in serials:
                serial.status = "returned"

            # إزالة المخزون (إرجاع للمورد)
            StockService.remove_stock(
                product_id=product_id,
                quantity=quantity,
                reference_type=GLRef.PURCHASE,
                reference_id=purchase_return.id,
                notes=gettext(f"مرتجع مشتريات: {return_number}"),
                warehouse_id=warehouse_id,
            )

            # عكس MWAC
            if mwac and tenant_id and warehouse_id:
                from models.product_cost_history import ProductCostHistory
                from models.product_warehouse_cost import ProductWarehouseCost

                pwc = _safe_for_update(
                    ProductWarehouseCost.query.filter_by(
                        tenant_id=tenant_id,
                        product_id=product_id,
                        warehouse_id=warehouse_id,
                    ),
                    label=f"purchase_return_PWC_{product_id}_{warehouse_id}",
                )
                if pwc and pwc.total_quantity > 0:
                    cost_history = (
                        ProductCostHistory.query.filter_by(
                            tenant_id=tenant_id,
                            product_id=product_id,
                            warehouse_id=warehouse_id,
                            movement_type="purchase",
                            reference_type=GLRef.PURCHASE,
                            reference_id=purchase.id,
                        )
                        .order_by(ProductCostHistory.id.desc())
                        .first()
                    )
                    original_unit_cost = abs(_D(str(cost_history.movement_unit_cost))) if cost_history else unit_cost

                    old_qty = pwc.total_quantity
                    old_value = pwc.total_value
                    old_avg = pwc.average_cost

                    new_qty, new_value, new_avg = StockService._mwac_calc(
                        old_qty, old_value, -quantity, original_unit_cost
                    )

                    pwc.total_quantity = new_qty if new_qty >= 0 else _D("0")
                    pwc.total_value = new_value if new_value >= 0 else _D("0")
                    pwc.average_cost = (
                        new_avg.quantize(_D("0.0001"), rounding=ROUND_HALF_UP) if new_qty > 0 else _D("0")
                    )
                    pwc.last_updated = datetime.now(UTC)

                    pch = ProductCostHistory(
                        tenant_id=tenant_id,
                        product_id=product_id,
                        warehouse_id=warehouse_id,
                        movement_type="purchase_reversal",
                        reference_type=GLRef.PURCHASE,
                        reference_id=purchase_return.id,
                        old_average_cost=(old_avg.quantize(_D("0.0001"), rounding=ROUND_HALF_UP) if old_avg else None),
                        new_average_cost=pwc.average_cost,
                        quantity_change=-quantity,
                        old_total_quantity=old_qty,
                        new_total_quantity=pwc.total_quantity,
                        old_total_value=old_value,
                        new_total_value=pwc.total_value,
                        movement_unit_cost=original_unit_cost.quantize(_D("0.0001"), rounding=ROUND_HALF_UP),
                    )
                    db.session.add(pch)

        if subtotal <= 0:
            current_app.logger.warning(
                "Purchase return rolled back: no lines for return %s",
                getattr(purchase_return, "return_number", None),
            )
            raise ValueError(gettext("يجب إرجاع منتج واحد على الأقل"))

        # حساب الضريبة التناسبية
        if purchase.tax_amount and purchase.subtotal and purchase.subtotal > 0:
            tax_ratio = subtotal / _D(str(purchase.subtotal))
            tax_amount = (_D(str(purchase.tax_amount)) * tax_ratio).quantize(_D("0.001"), rounding=ROUND_HALF_UP)

        purchase_return.subtotal = subtotal
        purchase_return.tax_amount = tax_amount

        # حساب رصيد المخزون شامل التكاليف الجمركية المرسملة (VAT-exclusive إذا كانت الأسعار شاملة)
        inventory_credit = subtotal
        if purchase.prices_include_vat:
            _tr = purchase.tax_rate
            try:
                tax_rate = Decimal(str(_tr)) if _tr is not None else Decimal("0")
            except (InvalidOperation, TypeError, ValueError):
                current_app.logger.warning("Unparseable purchase tax_rate %r; using 0", _tr, exc_info=True)
                tax_rate = Decimal("0")
            if tax_rate > 0:
                inventory_credit = (subtotal / (Decimal("1") + (tax_rate / Decimal("100")))).quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
        if capitalized:
            for return_line in purchase_return.lines:
                if return_line.purchase_line_id:
                    pl = next(
                        (line for line in purchase.lines if line.id == return_line.purchase_line_id),
                        None,
                    )
                    if pl and pl.landed_cost and pl.landed_cost > 0:
                        landed_ratio = (
                            _D(str(pl.landed_cost)) / _D(str(pl.line_total)) if pl.line_total > 0 else _D("0")
                        )
                        inventory_credit += (_D(str(return_line.line_total)) * landed_ratio).quantize(
                            _D("0.001"), rounding=ROUND_HALF_UP
                        )

        purchase_return.total_amount = inventory_credit + tax_amount
        purchase_return.calculate_totals(recalculate_tax=False)
        db.session.flush()

        # GL posting
        GLService.ensure_core_accounts(tenant_id=tenant_id)

        ap_account = GLService.get_account_code_for_concept(
            "AP", tenant_id=tenant_id, branch_id=purchase_return.branch_id
        )
        inventory_account = GLService.get_account_code_for_concept(
            "INVENTORY_ASSET", tenant_id=tenant_id, branch_id=purchase_return.branch_id
        )
        gl_lines = [
            {
                "account": ap_account,
                "concept_code": "AP",
                "debit": purchase_return.total_amount,
                "description": gettext(f"مرتجع مشتريات {return_number}"),
            },
            {
                "account": inventory_account,
                "concept_code": "INVENTORY_ASSET",
                "credit": inventory_credit,
                "description": gettext(f"إرجاع بضاعة للمورد {return_number}"),
                "warehouse_id": purchase.warehouse_id,
            },
        ]

        if tax_amount > 0 and should_post_vat_gl(tenant_id):
            gl_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "VAT_INPUT", tenant_id=tenant_id, branch_id=purchase_return.branch_id
                    ),
                    "concept_code": "VAT_INPUT",
                    "credit": tax_amount,
                    "description": gettext(f"عكس ضريبة مدخلات {return_number}"),
                }
            )

        post_or_fail(
            gl_lines,
            description=f"Purchase Return {return_number}",
            reference_type=GLRef.PURCHASE,
            reference_id=purchase_return.id,
            currency=purchase_return.currency,
            exchange_rate=purchase_return.exchange_rate,
            branch_id=branch_id,
            tenant_id=tenant_id,
        )

        if purchase.supplier:
            supplier = purchase.supplier
            supplier._locked()
            supplier.total_purchases_aed = max(
                (supplier.total_purchases_aed or _D("0")) - _D(str(purchase_return.amount_aed or 0)),
                _D("0"),
            )

        try:
            db.session.flush()
        except Exception:
            current_app.logger.exception(
                "Purchase return flush failed for %s",
                getattr(purchase_return, "return_number", None),
            )
            raise

        LoggingCore.log_audit("create", "purchase_returns", purchase_return.id)
        return purchase_return

    @staticmethod
    def create_quick_purchase(
        supplier_id: int,
        product_id: int,
        quantity: float,
        unit_cost,
        tenant_id: int | None = None,
        user_id: int | None = None,
    ):
        """Create a quick purchase with single line item (for AI wizard flows).

        This is the same money path as :meth:`create_purchase`: stock, AP, VAT
        and the supplier sub-ledger all move together in the caller's atomic
        transaction. A purchase with no warehouse is left unposted, matching
        the legacy "no warehouse, no stock" behaviour, rather than posting a
        half entry.
        """
        from models import Purchase, PurchaseLine, Warehouse
        from utils.currency_utils import resolve_tenant_base_currency

        wh = Warehouse.query.filter_by(tenant_id=tenant_id, is_active=True).first() if tenant_id else None
        # Never fall back to a global lookup once a tenant is scoped — that
        # would silently post another tenant's supplier to this tenant's AP.
        if tenant_id:
            supplier = Supplier.query.filter_by(id=supplier_id, tenant_id=tenant_id).first()
        else:
            supplier = Supplier.query.filter_by(id=supplier_id).first()

        line_total = (Decimal(str(unit_cost)) * Decimal(str(quantity))).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_UP
        )
        purchase = Purchase(
            supplier_id=supplier_id,
            purchase_number=generate_number("PUR", Purchase, "purchase_number", tenant_id=tenant_id),
            supplier_name=supplier.name if supplier else "",
            supplier_phone=supplier.phone if supplier else None,
            supplier_email=supplier.email if supplier else None,
            total_amount=line_total,
            amount=line_total,
            amount_aed=line_total,
            currency=resolve_tenant_base_currency(tenant_id=tenant_id),
            exchange_rate=1,
            user_id=user_id,
        )
        if tenant_id:
            purchase.tenant_id = tenant_id
        if wh:
            purchase.warehouse_id = wh.id
            if getattr(wh, "branch_id", None):
                purchase.branch_id = wh.branch_id
        # Statutory rate and VAT-inclusive pricing come from the tenant, never
        # from the wizard payload — the same defaults create_purchase uses.
        try:
            purchase.tax_rate = normalize_tax_rate(None, tenant_id) if tenant_id else Decimal("0")
            from utils.tax_settings import get_prices_include_vat

            purchase.prices_include_vat = get_prices_include_vat(
                tenant_id=tenant_id, branch_id=getattr(wh, "branch_id", None) if wh else None
            )
        except Exception:
            current_app.logger.warning("Quick purchase tax profile resolution failed; using zero VAT", exc_info=True)
            purchase.tax_rate = Decimal("0")
            purchase.prices_include_vat = False

        db.session.add(purchase)
        db.session.flush()

        purchase_line = PurchaseLine(
            tenant_id=tenant_id,
            purchase_id=purchase.id,
            product_id=product_id,
            quantity=quantity,
            unit_cost=Decimal(str(unit_cost)),
            line_total=line_total,
            amount_aed=line_total * Decimal(str(purchase.exchange_rate or 1)),
        )
        db.session.add(purchase_line)
        db.session.flush()
        if purchase_line not in purchase.lines:
            purchase.lines.append(purchase_line)

        if wh is None:
            return purchase

        purchase.subtotal = line_total
        purchase.calculate_totals()

        StockService.add_stock(
            product_id=product_id,
            quantity=quantity,
            reference_type=GLRef.PURCHASE,
            reference_id=purchase.id,
            warehouse_id=wh.id,
        )

        GLService.ensure_core_accounts(tenant_id=tenant_id)
        inventory_debit = max((purchase.taxable_amount or Decimal("0")), Decimal("0"))
        gl_lines = [
            {
                "account": GLService.get_account_code_for_concept(
                    "INVENTORY_ASSET", tenant_id=tenant_id, branch_id=purchase.branch_id
                ),
                "concept_code": "INVENTORY_ASSET",
                "debit": inventory_debit,
                "description": gettext(f"شراء بضاعة {purchase.purchase_number}"),
                "warehouse_id": wh.id,
            },
            {
                "account": GLService.get_account_code_for_concept(
                    "AP", tenant_id=tenant_id, branch_id=purchase.branch_id
                ),
                "concept_code": "AP",
                "credit": purchase.total_amount,
                "description": gettext(f"ذمم دائنة - مورد: {purchase.supplier_name}"),
            },
        ]
        if purchase.tax_amount > Decimal("0") and should_post_vat_gl(tenant_id):
            gl_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "VAT_INPUT", tenant_id=tenant_id, branch_id=purchase.branch_id
                    ),
                    "concept_code": "VAT_INPUT",
                    "debit": purchase.tax_amount,
                    "description": gettext(f"ضريبة مدخلات (شراء) {purchase.purchase_number}"),
                }
            )
        post_or_fail(
            gl_lines,
            description=f"Purchase {purchase.purchase_number}",
            reference_type=GLRef.PURCHASE,
            reference_id=purchase.id,
            currency=purchase.currency,
            exchange_rate=purchase.exchange_rate,
            branch_id=purchase.branch_id,
            tenant_id=tenant_id,
        )

        if supplier:
            supplier.apply_purchase(purchase.amount_aed)

        db.session.flush()
        return purchase

    @staticmethod
    def delete_purchase(purchase, has_supplier: bool = True):
        """Delete a purchase and its lines. Reverses supplier AP exactly once.

        A purchase increased ``total_purchases_aed`` via ``apply_purchase``, so
        the reversal must use the same field - ``apply_payment`` would have
        driven ``total_paid_aed`` negative and inflated the payable.
        """
        if has_supplier and purchase.supplier_id:
            from models import Supplier

            supplier = Supplier.query.filter_by(id=purchase.supplier_id, tenant_id=purchase.tenant_id).first()
            if supplier:
                supplier.apply_purchase(-Decimal(str(purchase.amount_aed or 0)))
        PurchaseLine.query.filter_by(purchase_id=purchase.id, tenant_id=purchase.tenant_id).delete()
        db.session.delete(purchase)

    @staticmethod
    def count_linked_cheques(purchase_id, tenant_id=None):
        """Number of cheques linked to a purchase within the tenant."""
        from models import Cheque

        return Cheque.query.filter_by(purchase_id=purchase_id, tenant_id=tenant_id).count()

    @staticmethod
    def has_stock_movements(purchase_id):
        """True when the purchase produced stock movements."""
        from models.stock_movement import StockMovement

        return (
            StockMovement.query.filter_by(
                reference_type=GLRef.PURCHASE,
                reference_id=purchase_id,
            ).count()
            > 0
        )

    @staticmethod
    def get_tenant_supplier(supplier_id, tenant_id=None):
        """Fetch a supplier scoped to the given tenant (None when absent)."""
        return Supplier.query.filter_by(id=supplier_id, tenant_id=tenant_id).first()

    @staticmethod
    def get_returns_with_lines(purchase_id, tenant_id=None):
        """(returns, return_lines) for a purchase, newest returns first."""
        returns_query = PurchaseReturn.query.filter(
            PurchaseReturn.purchase_id == purchase_id,
        )
        if tenant_id is not None:
            returns_query = returns_query.filter(PurchaseReturn.tenant_id == tenant_id)
        returns = returns_query.order_by(PurchaseReturn.created_at.desc()).all()
        return_lines = (
            PurchaseReturnLine.query.filter(PurchaseReturnLine.return_id.in_([r.id for r in returns])).all()
            if returns
            else []
        )
        return returns, return_lines

    @staticmethod
    def list_requisitions(tenant_id=None):
        """All purchase requisitions for the tenant, newest first."""
        from models import PurchaseRequisition

        return (
            PurchaseRequisition.query.filter_by(tenant_id=tenant_id)
            .order_by(PurchaseRequisition.created_at.desc())
            .all()
        )

    @staticmethod
    def list_active_products(tenant_id=None):
        """Active products for the tenant ([] when tenant is unknown)."""
        if not tenant_id:
            return []
        return Product.query.filter_by(tenant_id=tenant_id, is_active=True).all()

    @staticmethod
    def list_goods_receipts(tenant_id=None):
        """All goods receipts for the tenant, newest first."""
        from models import GoodsReceipt

        return GoodsReceipt.query.filter_by(tenant_id=tenant_id).order_by(GoodsReceipt.created_at.desc()).all()

    @staticmethod
    def list_receivable_purchase_orders(tenant_id=None):
        """Purchase orders open for receiving ([] when tenant is unknown)."""
        from models import PurchaseOrder

        if not tenant_id:
            return []
        return PurchaseOrder.query.filter(
            PurchaseOrder.tenant_id == tenant_id,
            PurchaseOrder.status.in_(["confirmed", "partially_received"]),
        ).all()
