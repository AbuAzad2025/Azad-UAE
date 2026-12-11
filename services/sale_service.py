from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import current_app
from flask_babel import gettext

from extensions import db
from models import PartnerCommissionEntry, Payment, Sale, SaleLine, Tenant
from services.commission_gl_service import post_sale_commissions
from services.einvoice_service import EInvoiceService
from services.exchange_rate_service import ExchangeRateService
from services.gl_posting import post_or_fail
from services.gl_service import GLService
from services.promotion_service import PromotionService
from services.stock_service import StockService
from utils.branching import ensure_warehouse_access
from utils.currency_utils import (
    convert_and_quantize_aed,
    get_system_default_currency,
    resolve_default_currency,
    resolve_tenant_base_currency,
)
from utils.db_safety import retry_transaction
from utils.field_validators import (
    canonical_payment_type,
    validate_currency_code,
    validate_payment_method,
    validate_sale_status,
)
from utils.gl_reference_types import GLRef
from utils.helpers import generate_number
from utils.tax_settings import normalize_tax_rate, should_post_vat_gl
from utils.tenanting import get_active_tenant_id


class SaleService:
    @staticmethod
    def _ensure_discount_within_subtotal(discount_decimal, subtotal):
        if discount_decimal is None or subtotal is None:
            return
        if discount_decimal > subtotal:
            raise ValueError(
                gettext(f"⚠️ قيمة الخصم تتجاوز إجمالي الفاتورة.\n💡 الحد الأقصى المسموح للخصم هو {subtotal}")
            )

    @staticmethod
    def _resolve_missing_exchange_rate(exchange_rate, currency, tenant_id):
        """Return a positive FX rate.

        A missing/blank rate may default to parity (1) ONLY when the
        transaction currency is the tenant's base currency. For a non-base
        currency we must resolve a known/admin/online rate or reject; an
        invalid (non-numeric or <=0) provided rate is always rejected.
        """
        base = (resolve_tenant_base_currency(tenant_id=tenant_id) or "").strip().upper()
        txn = (currency or "").strip().upper()
        raw = exchange_rate
        if raw is not None and str(raw).strip() != "":
            try:
                rate = Decimal(str(raw))
            except Exception as exc:  # noqa: BLE001 - re-raise as a domain error
                raise ValueError(f"Invalid exchange rate: {raw!r}") from exc
            if not rate.is_finite():
                raise ValueError(f"Invalid exchange rate (non-finite): {raw!r}")
            if rate <= 0:
                raise ValueError(f"Invalid exchange rate: {raw!r}")
            return rate
        # Missing rate:
        if txn == base or (not txn and base == ""):
            return Decimal("1")
        from services.exchange_rate_service import ExchangeRateService

        info = ExchangeRateService.resolve_exchange_rate_for_transaction(txn or base, base, tenant_id=tenant_id)
        if not info.get("ok") or not info.get("rate"):
            raise ValueError(f"Exchange rate required to convert {txn or 'unknown'} -> {base or 'unknown'}")
        try:
            rate = Decimal(str(info["rate"]))
        except Exception as exc:  # noqa: BLE001 - re-raise as a domain error
            raise ValueError(f"Invalid exchange rate resolved: {info.get('rate')!r}") from exc
        if not rate.is_finite():
            raise ValueError(f"Invalid exchange rate resolved (non-finite): {info.get('rate')!r}")
        if rate <= 0:
            raise ValueError(f"Invalid exchange rate resolved: {info.get('rate')!r}")
        return rate

    @staticmethod
    def _commission_margin(revenue_excl_vat, cost_basis_base, exchange_rate):
        """Profit margin in invoice currency.

        Cost is recorded in base currency, so it is converted INTO the
        invoice currency first — subtracting base cost from foreign revenue
        (or vice versa) would corrupt the margin. FX identity (rate 1, e.g.
        domestic-currency invoices) leaves the cost untouched.
        """
        fx_rate = Decimal(str(exchange_rate or 1))
        cost = Decimal(str(cost_basis_base or 0))
        if fx_rate > 0 and fx_rate != Decimal("1"):
            cost = (cost / fx_rate).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        return (Decimal(str(revenue_excl_vat or 0)) - cost).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    @staticmethod
    def recompute_commission_basis(entry, sale, line):
        """Re-derive one historical commission entry on the current basis.

        Returns ``(profit_margin, base_amount_aed, commission_amount_aed)``
        in the invoice/base currencies per the FX-consistent margin and
        per-line VAT category rules. Used by the explicit re-basis script
        for test data — never called silently by the application.
        """
        from decimal import ROUND_HALF_UP, Decimal

        line_total = Decimal(str(line.line_total or 0))
        category = (getattr(line, "tax_category", None) or "standard").strip().lower()
        rate = Decimal(str(getattr(sale, "tax_rate", 0) or 0))
        if getattr(sale, "prices_include_vat", False) is True and rate > 0 and category not in ("zero", "exempt"):
            revenue_excl = (line_total / (Decimal("1") + rate / Decimal("100"))).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
        else:
            revenue_excl = line_total
        margin = SaleService._commission_margin(
            revenue_excl, Decimal(str(entry.cost_basis or 0)), getattr(sale, "exchange_rate", 1)
        )
        base = SaleService._commission_base_aed(
            margin,
            getattr(sale, "exchange_rate", 1),
            currency=getattr(entry, "currency", None),
            tenant_id=getattr(entry, "tenant_id", None),
        )
        pct = Decimal(str(entry.percentage or 0))
        commission = (base * pct / Decimal("100")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if commission <= Decimal("0"):
            commission = Decimal("0")
        return margin, base, commission

    @staticmethod
    def _commission_base_aed(profit_margin, exchange_rate, currency=None, tenant_id=None):
        if profit_margin <= Decimal("0"):
            return Decimal("0")
        try:
            return convert_and_quantize_aed(
                profit_margin,
                currency or get_system_default_currency(),
                exchange_rate,
                tenant_id=tenant_id,
            )
        except Exception:
            current_app.logger.warning("Commission base currency conversion failed; using raw margin", exc_info=True)
            return profit_margin

    @staticmethod
    def _apply_invoice_discount_to_commissions(
        commission_context,
        subtotal,
        total_discount,
        exchange_rate,
        currency=None,
        tenant_id=None,
        prices_include_vat=False,
        tax_rate=None,
    ):
        """Allocate the invoice-level discount across commission entries.

        A sale-level discount is computed after the lines, so each line's
        commission context (entry, line total, margin, percentage, base) is
        reduced by its pro-rata share of the discount before the GL posting
        in ``fulfill_sale`` reads the entries. Shipping is excluded on
        purpose: it is a service charge, not product margin. When prices
        include VAT the discount share is stripped of VAT first, because
        the margin it reduces is already VAT-excluded.
        """
        from decimal import ROUND_HALF_UP, Decimal

        total_discount = Decimal(str(total_discount or 0))
        subtotal = Decimal(str(subtotal or 0))
        if total_discount <= Decimal("0") or subtotal <= Decimal("0"):
            return
        rate = Decimal(str(tax_rate or 0))
        for entry, line_total_dec, profit_margin, pct, base_amount in commission_context:
            share = (line_total_dec / subtotal * total_discount).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            if prices_include_vat and rate > 0:
                share = (share / (Decimal("1") + rate / Decimal("100"))).quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
            converted_share = SaleService._commission_base_aed(
                share,
                exchange_rate,
                currency=currency,
                tenant_id=tenant_id,
            )
            new_base = base_amount - converted_share
            if new_base < Decimal("0"):
                new_base = Decimal("0")
            new_base = new_base.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            entry.base_amount_aed = new_base
            new_margin = profit_margin - share
            if new_margin < Decimal("0"):
                new_margin = Decimal("0")
            entry.profit_margin = new_margin.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            entry.commission_amount_aed = (new_base * pct / Decimal("100")).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )

    @staticmethod
    @retry_transaction("create_sale")
    def create_sale(
        customer,
        seller,
        lines_data,
        warehouse_id=None,
        currency=None,
        user_exchange_rate=None,
        rate_source=None,
        rate_fetched_at=None,
        discount_amount=0,
        shipping_cost=0,
        tax_rate=None,
        notes=None,
        payment_data=None,
        payments_data=None,
        source="internal",
        sale_status=None,
        checkout_payment_method=None,
        defer_fulfillment=False,
        sales_rep_id=None,
        promotion_evaluation=None,
    ):
        """
        Create a new sale with proper validations and decimal precision
        All financial calculations use Decimal for accuracy
        Uses database transaction with automatic rollback on error
        """
        # Input validations
        if not customer or not customer.is_active:
            raise ValueError("⚠️ العميل غير صالح أو غير نشط.\n💡 اختر عميل نشط من القائمة أو قم بتفعيله.")

        if not seller or not seller.is_active:
            raise ValueError(gettext("البائع غير صالح أو غير نشط"))

        if not lines_data or len(lines_data) == 0:
            raise ValueError('⚠️ يجب إضافة منتج واحد على الأقل للفاتورة.\n💡 اضغط زر "➕ إضافة صف" واختر منتجاً.')

        if not currency:
            try:
                active_tid = get_active_tenant_id()
                currency = resolve_default_currency(Tenant.query.get(active_tid) if active_tid else None)
            except Exception:
                current_app.logger.warning("Tenant currency resolution failed; using system default", exc_info=True)
                currency = get_system_default_currency()
        currency = (currency or "").strip() or get_system_default_currency()
        currency = validate_currency_code(currency)

        # Validate discount and tax (rate finalized after tenant/warehouse resolved).
        # tax_rate=None means "not specified" → the tenant/country statutory
        # default (utils/tax_settings.py). Explicit 0 means exempt/zero-rated.
        discount_decimal = Decimal(str(discount_amount)) if discount_amount else Decimal("0")
        shipping_decimal = Decimal(str(shipping_cost)) if shipping_cost else Decimal("0")
        raw_tax_rate = None if tax_rate is None else Decimal(str(tax_rate))

        if discount_decimal < Decimal("0"):
            raise ValueError(gettext("قيمة الخصم لا يمكن أن تكون سالبة"))

        if shipping_decimal < Decimal("0"):
            raise ValueError(gettext("تكلفة الشحن لا يمكن أن تكون سالبة"))

        # SaaS quota — a confirmed sale consumes both monthly quotas. No-op
        # outside a tenant/request context (owner/platform flows).
        from utils.tenant_limits import check_invoices_monthly_limit, check_sales_monthly_limit

        check_sales_monthly_limit()
        check_invoices_monthly_limit()

        # تحديد المستودع بطريقة ذكية مع عزل التينانت
        from models import Warehouse

        tenant_id = (
            get_active_tenant_id(seller)
            or (seller.tenant_id if seller is not None else None)
            or (customer.tenant_id if customer is not None else None)
        )
        if not warehouse_id:
            warehouse = None
            seller_branch_id = seller.branch_id if seller is not None else None
            warehouse_query = Warehouse.query.filter_by(is_active=True)
            if tenant_id is not None:
                warehouse_query = warehouse_query.filter_by(tenant_id=tenant_id)
            if seller_branch_id:
                warehouse_query = warehouse_query.filter_by(branch_id=seller_branch_id)
            warehouse = warehouse_query.filter_by(is_main=True).first() or warehouse_query.first()
            if warehouse:
                warehouse_id = warehouse.id
        else:
            warehouse = ensure_warehouse_access(warehouse_id, user=seller)

        if not warehouse_id or not warehouse:
            raise ValueError("⚠️ لا يوجد مستودع متاح لهذا الفرع.\n💡 أنشئ مستودعاً للفرع أو اختر مستودعاً صحيحاً.")

        sale_branch_id = warehouse.branch_id or seller.branch_id
        if sale_branch_id is None and tenant_id is not None:
            # A branchless warehouse (and a poster with no branch) otherwise
            # leaves the document in no branch dimension while the cash lands
            # in the tenant's single branch drawer. The trial balance then
            # shows the same account twice (None + branch) and cannot be
            # reconciled per branch. Fall back to the tenant's main branch.
            from models import Branch

            main_branch = (
                Branch.query.filter_by(tenant_id=int(tenant_id), is_main=True, is_active=True).first()
                or Branch.query.filter_by(tenant_id=int(tenant_id), is_active=True).first()
            )
            if main_branch is not None:
                sale_branch_id = main_branch.id
        tax_rate_decimal = normalize_tax_rate(raw_tax_rate, tenant_id)

        from utils.tax_settings import get_prices_include_vat

        prices_include_vat = get_prices_include_vat(tenant_id=tenant_id, branch_id=sale_branch_id)

        try:
            sale_number = generate_number("S", Sale, "sale_number", tenant_id=tenant_id)
            paid_amount_aed = Decimal("0")

            from utils.currency_utils import resolve_tenant_base_currency

            base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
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
                        'أو أدخل سعراً في حقل "سعر الصرف" بالفاتورة.'
                    )
                )
            exchange_rate = Decimal(str(rate_info["rate"]))

            # Validate exchange rate
            if exchange_rate <= Decimal("0"):
                raise ValueError(gettext("سعر الصرف غير صالح"))

            # Create Sale Header
            sale = Sale(
                tenant_id=tenant_id,
                sale_number=sale_number,
                customer_id=customer.id,
                seller_id=seller.id,
                sales_rep_id=sales_rep_id,
                warehouse_id=warehouse_id,
                branch_id=sale_branch_id,
                currency=currency,
                exchange_rate=exchange_rate,
                rate_source=rate_source,
                rate_fetched_at=rate_fetched_at,
                discount_amount=discount_decimal,
                shipping_cost=shipping_decimal,
                tax_rate=tax_rate_decimal,
                prices_include_vat=prices_include_vat,
                total_amount=Decimal("0"),
                amount=Decimal("0"),
                amount_aed=Decimal("0"),
                notes=notes,
            )

            db.session.add(sale)
            db.session.flush()  # Get ID for lines

            subtotal = Decimal("0")
            commission_context = []

            for line_data in lines_data:
                product = line_data["product"]
                quantity = Decimal(str(line_data["quantity"]))

                # Validate quantity
                if quantity <= Decimal("0"):
                    raise ValueError(
                        f'⚠️ المنتج "{product.name}": الكمية يجب أن تكون أكبر من صفر.\n💡 أدخل كمية صحيحة مثل: 1, 2, 5, 10'
                    )

                # Check stock availability
                available, msg = StockService.check_availability_in_warehouse(product.id, quantity, warehouse_id)
                if not available:
                    raise ValueError(f"{product.name}: {msg}")

                # Get unit price
                if line_data.get("unit_price"):
                    unit_price = Decimal(str(line_data["unit_price"]))
                else:
                    unit_price = product.get_price_for_customer(customer.customer_type)

                # Validate unit price
                if unit_price <= Decimal("0"):
                    raise ValueError(
                        f'⚠️ المنتج "{product.name}": السعر يجب أن يكون أكبر من صفر.\n💡 أدخل سعر صحيح بالدرهم.'
                    )

                discount_percent = Decimal(str(line_data.get("discount_percent", 0)))

                # Validate line discount
                if discount_percent < Decimal("0") or discount_percent > Decimal("100"):
                    raise ValueError(f"{product.name}: نسبة الخصم يجب أن تكون بين 0 و 100")

                # --- Serial Number Handling ---
                if product.has_serial_number:
                    from utils.serial_helpers import extract_serials, validate_serials

                    clean_serials = extract_serials(line_data)
                    validate_serials(clean_serials, product.name, int(quantity))

                    from models import ProductSerial

                    for sn in clean_serials:
                        existing_sn = ProductSerial.query.filter_by(
                            tenant_id=tenant_id, product_id=product.id, serial_number=sn
                        ).first()

                        if existing_sn:
                            if existing_sn.status not in ["available", "returned"]:
                                raise ValueError(
                                    f'⚠️ السيريال "{sn}" للمنتج "{product.name}" غير متاح للبيع (حالة: {existing_sn.status}).'
                                )
                            if warehouse_id and existing_sn.warehouse_id and existing_sn.warehouse_id != warehouse_id:
                                raise ValueError(f'⚠️ السيريال "{sn}" موجود في مستودع مختلف. يرجى تحويل المخزون أولاً.')
                        else:
                            allow_onsale = current_app.config.get("ALLOW_SERIAL_CREATION_ON_SALE", False)
                            if not allow_onsale:
                                raise ValueError(
                                    f'⚠️ السيريال "{sn}" للمنتج "{product.name}" غير موجود في النظام.\n💡 يجب إدخال الأرقام التسلسلية أثناء استلام المشتريات.'
                                )
                            existing_sn = ProductSerial(
                                tenant_id=tenant_id,
                                product_id=product.id,
                                serial_number=sn,
                                status="available",
                                warehouse_id=warehouse_id,
                            )
                            db.session.add(existing_sn)
                            db.session.flush()

                # Create Sale Line

                # Create Sale Line
                line = SaleLine(
                    tenant_id=tenant_id,
                    sale_id=sale.id,
                    product_id=product.id,
                    quantity=quantity,
                    unit_price=unit_price,
                    discount_percent=discount_percent,
                    cost_price=(Decimal(str(product.cost_price)) if product.cost_price else Decimal("0")),
                    line_total=Decimal("0"),  # Initialize with 0
                    amount_aed=Decimal("0"),
                    notes=line_data.get("notes"),  # Pass notes if any
                    # Per-line VAT category — taken from the product; the
                    # tenant's enable_tax_categories switch gates whether
                    # zero/exempt products post as anything other than standard.
                    tax_category=((getattr(product, "tax_category", None) or "standard").strip().lower()),
                )

                # Calculate total before flush
                line.calculate_line_total()

                # --- Warranty tracking (P3): explicit per-line override wins;
                # otherwise auto-derive from the product's warranty_days ---
                _ws_str = (line_data.get("warranty_start_date") or "").strip()
                _we_str = (line_data.get("warranty_end_date") or "").strip()
                if _ws_str or _we_str:
                    try:
                        if _ws_str:
                            line.warranty_start_date = datetime.strptime(_ws_str, "%Y-%m-%d")
                        if _we_str:
                            line.warranty_end_date = datetime.strptime(_we_str, "%Y-%m-%d")
                    except (ValueError, TypeError):
                        current_app.logger.warning("Invalid warranty dates ignored for product %s", product.id)
                elif getattr(product, "warranty_days", 0) and int(product.warranty_days) > 0:
                    _w_start = sale.sale_date or datetime.now(UTC)
                    line.warranty_start_date = _w_start
                    line.warranty_end_date = _w_start + timedelta(days=int(product.warranty_days))

                db.session.add(line)
                db.session.flush()  # Get Line ID for serials

                subtotal += line.line_total

                # --- Partner Commission: calculated on NET PROFIT MARGIN (revenue - COGS) ---
                # Revenue excl VAT. Zero/exempt lines carry no VAT, so their
                # (possibly VAT-inclusive) total is never grossed down.
                line_total_dec = Decimal(str(line.line_total))
                line_category = (getattr(line, "tax_category", None) or "standard").strip().lower()
                if sale.prices_include_vat and sale.tax_rate > 0 and line_category not in ("zero", "exempt"):
                    revenue_excl_vat = (
                        line_total_dec / (Decimal("1") + Decimal(str(sale.tax_rate)) / Decimal("100"))
                    ).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                else:
                    revenue_excl_vat = line_total_dec

                # Resolve unit cost from MWAC (or fallback to line.cost_price)
                try:
                    unit_cost, cost_source = StockService._resolve_cogs_unit_cost(
                        product.id,
                        warehouse_id,
                        tenant_id,
                        line_cost_price=line.cost_price,
                    )
                except Exception:
                    current_app.logger.warning(
                        "COGS resolution failed for product %s; falling back to line cost price",
                        product.id,
                        exc_info=True,
                    )
                    unit_cost = Decimal(str(line.cost_price)) if line.cost_price else Decimal("0")

                qty_dec = Decimal(str(line.quantity)) if line.quantity else Decimal("0")
                cost_basis = (unit_cost * qty_dec).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                profit_margin = SaleService._commission_margin(revenue_excl_vat, cost_basis, exchange_rate)

                base_amount = SaleService._commission_base_aed(
                    profit_margin,
                    exchange_rate,
                    currency=getattr(sale, "currency", None),
                    tenant_id=tenant_id,
                )

                for ps in getattr(product, "partner_shares", []) or []:
                    partner_customer_id = getattr(ps, "partner_customer_id", None)
                    if not partner_customer_id:
                        continue
                    # Validate partner belongs to same tenant
                    from models import Customer

                    partner = Customer.query.filter_by(
                        id=partner_customer_id,
                        tenant_id=tenant_id,
                        customer_type="partner",
                    ).first()
                    if not partner:
                        current_app.logger.warning(
                            "Partner commission skipped: partner_customer_id=%s not found or not a partner in tenant=%s",
                            partner_customer_id,
                            tenant_id,
                        )
                        continue
                    pct = Decimal(str(getattr(ps, "percentage", 0) or 0))
                    if pct <= Decimal("0"):
                        continue
                    commission_amount = (base_amount * (pct / Decimal("100"))).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP
                    )
                    if commission_amount <= Decimal("0"):
                        continue
                    entry = PartnerCommissionEntry(
                        tenant_id=tenant_id,
                        branch_id=sale_branch_id,
                        warehouse_id=warehouse_id,
                        sale_id=sale.id,
                        sale_line_id=line.id,
                        partner_customer_id=partner_customer_id,
                        product_id=product.id,
                        percentage=pct,
                        currency=currency,
                        base_currency=base_currency,
                        cost_basis=cost_basis,
                        profit_margin=profit_margin,
                        base_amount_aed=base_amount,
                        commission_amount_aed=commission_amount,
                    )
                    db.session.add(entry)
                    commission_context.append((entry, line_total_dec, profit_margin, pct, base_amount))

                # --- Link Serials to Sale Line ---
                if product.has_serial_number:
                    from models import ProductSerial
                    from utils.serial_helpers import extract_serials

                    clean_serials = extract_serials(line_data)
                    for sn in clean_serials:
                        serial_obj = ProductSerial.query.filter_by(
                            tenant_id=tenant_id, product_id=product.id, serial_number=sn
                        ).first()
                        if serial_obj:
                            serial_obj.status = "sold"
                            serial_obj.sale_line_id = line.id
                            serial_obj.warehouse_id = warehouse_id
                            if product.warranty_days > 0:
                                serial_obj.warranty_start_date = datetime.now()
                                serial_obj.warranty_end_date = datetime.now() + timedelta(days=product.warranty_days)
                            db.session.add(serial_obj)

            sale.subtotal = subtotal

            SaleService._ensure_discount_within_subtotal(discount_decimal, sale.subtotal)

            # Phase 1 promotion engine: record auto-applied promotional
            # discounts distinctly from the manual discount_amount.
            promo_total = Decimal("0")
            if promotion_evaluation:
                promo_total = PromotionService.record_applied_promotions(sale, promotion_evaluation)
                if promo_total < Decimal("0") or promo_total > sale.subtotal:
                    raise ValueError(gettext("قيمة الخصم الترويجي غير صالحة"))
            # The manual discount and the auto-applied promotions share one
            # ceiling: either alone may fit while their sum still drives the
            # taxable total (and the AR/GL lines) below zero.
            SaleService._ensure_discount_within_subtotal(discount_decimal + promo_total, sale.subtotal)

            # Product-partner commissions are computed per line before the
            # invoice-level discount exists; re-base them on the discounted
            # margin so a discounted line does not inflate the payout.
            SaleService._apply_invoice_discount_to_commissions(
                commission_context,
                subtotal,
                discount_decimal + promo_total,
                exchange_rate,
                currency=currency,
                tenant_id=tenant_id,
                prices_include_vat=bool(getattr(sale, "prices_include_vat", False)),
                tax_rate=sale.tax_rate,
            )

            sale.calculate_totals()

            # Handle payment if provided
            prepared_payments = None
            if payments_data:
                # Phase 2 split tenders — each chunk converted exactly via
                # convert_and_quantize_aed; overpayment pooled and booked once.
                prepared_payments = SaleService.prepare_split_payments(payments_data, tenant_id=tenant_id)
                paid_amount_aed = sum((p["amount_aed"] for p in prepared_payments), Decimal("0"))
                if paid_amount_aed <= Decimal("0"):
                    raise ValueError(gettext("مجموع الدفعات يجب أن يكون أكبر من صفر"))
                sale.paid_amount_aed = paid_amount_aed
            elif payment_data:
                paid_amount = Decimal(str(payment_data.get("amount", 0)))
                payment_currency = (
                    (payment_data.get("currency") or "").strip()
                    or (sale.currency if sale is not None else "")
                    or resolve_tenant_base_currency(tenant_id=(sale.tenant_id if sale is not None else None))
                )
                payment_exchange_rate = payment_data.get("exchange_rate")

                # Convert payment to base. A missing rate is parity only for a
                # base-currency payment; otherwise resolve or reject.
                payment_exchange_decimal = SaleService._resolve_missing_exchange_rate(
                    payment_exchange_rate,
                    payment_currency,
                    (sale.tenant_id if sale is not None else None),
                )
                paid_amount_aed = convert_and_quantize_aed(
                    paid_amount,
                    payment_currency,
                    payment_exchange_decimal,
                    tenant_id=(sale.tenant_id if sale is not None else None),
                )

                # Validate payment amount (in base currency)
                if payment_exchange_decimal <= Decimal("0") or paid_amount_aed < Decimal("0"):
                    raise ValueError(gettext("مبلغ الدفع لا يمكن أن يكون سالب"))

                sale.paid_amount = paid_amount  # في عملة الفاتورة
                sale.paid_amount_aed = paid_amount_aed  # محول لعملة الأساس

                # Handle overpayment. Cash overpayment is change handed back
                # at the till — never a customer credit.
                if paid_amount_aed > sale.amount_aed:
                    overpayment = paid_amount_aed - sale.amount_aed
                    if (payment_data.get("payment_method") or "").strip().lower() == "cash":
                        overpayment_cur = (overpayment / payment_exchange_decimal).quantize(
                            Decimal("0.001"), rounding=ROUND_HALF_UP
                        )
                        sale.paid_amount = paid_amount - overpayment_cur
                        sale.paid_amount_aed = sale.amount_aed
                        payment_note = f"\n[باقي نقدي] أُعيد {overpayment} للزبون نقداً"
                    else:
                        payment_note = f"\n[دفع زائد] مبلغ {overpayment} {sale.base_currency or 'ILS'} سُجّل كرصيد للزبون"
                    sale.notes = (sale.notes or "") + payment_note

                # Add payment currency info to notes if not default
                default_curr = resolve_tenant_base_currency(tenant_id=(sale.tenant_id if sale is not None else None))
                if payment_currency.upper() != default_curr.upper():
                    payment_note = f"\n[دفعة] {paid_amount} {payment_currency} = {paid_amount_aed} {default_curr} (سعر: {payment_exchange_rate})"
                    sale.notes = (sale.notes or "") + payment_note

            sale.calculate_totals()

            db.session.flush()

            sale.source = source or "internal"
            if sale_status:
                sale.status = validate_sale_status(sale_status)
            if checkout_payment_method:
                sale.checkout_payment_method = str(checkout_payment_method).strip().lower()[:50]

            if defer_fulfillment:
                try:
                    db.session.flush()
                except Exception:
                    current_app.logger.exception("Deferred sale flush failed for %s", sale.sale_number)
                    raise

                current_app.logger.info(f"Sale created (deferred): {sale.sale_number}")
                return sale

            SaleService.fulfill_sale(
                sale,
                payment_data=payment_data,
                paid_amount_aed=paid_amount_aed,
                payments_data=prepared_payments,
            )

            try:
                db.session.flush()
            except Exception:
                current_app.logger.exception("Sale flush failed for %s", sale.sale_number)
                raise

            current_app.logger.info(f"Sale created: {sale.sale_number}")

            return sale

        except Exception:
            current_app.logger.exception("Sale creation failed for customer %s", getattr(customer, "id", None))
            raise

    @staticmethod
    def fulfill_sale(
        sale,
        payment_data=None,
        paid_amount_aed=None,
        payments_data=None,
        *,
        revenue_concept="SALES_REVENUE",
        cogs_concept="COGS",
    ):
        """
        Deduct stock, post GL, commissions, and customer balances for an existing sale.
        Used at POS checkout and when confirming deferred online store orders.
        """
        customer = sale.customer
        if not customer:
            raise ValueError(gettext("العميل غير موجود"))

        warehouse_id = sale.warehouse_id
        tenant_id = sale.tenant_id if sale is not None else None

        if SaleService.has_inventory_posted(sale):
            raise ValueError(gettext("تم تنفيذ المخزون لهذه الفاتورة مسبقاً"))

        for line in sale.lines:
            available, msg = StockService.check_availability_in_warehouse(line.product_id, line.quantity, warehouse_id)
            if not available:
                product_name = line.product.name if line.product else str(line.product_id)
                raise ValueError(f"{product_name}: {msg}")

        StockService.process_sale_lines(sale, warehouse_id)

        paid_aed = Decimal(str(paid_amount_aed)) if paid_amount_aed is not None else Decimal("0")
        if payments_data:
            prepared = payments_data
            if "amount_aed" not in prepared[0]:
                prepared = SaleService.prepare_split_payments(prepared, tenant_id=tenant_id)
            SaleService._create_split_payments(sale, prepared)
        elif payment_data and payment_data.get("amount", 0) > 0:
            paid_amount = Decimal(str(payment_data.get("amount", 0)))
            payment_currency = (
                (payment_data.get("currency") or "").strip()
                or (sale.currency if sale is not None else "")
                or resolve_tenant_base_currency(tenant_id=tenant_id)
            )
            payment_exchange_rate = payment_data.get("exchange_rate")
            payment_exchange_decimal = SaleService._resolve_missing_exchange_rate(
                payment_exchange_rate, payment_currency, tenant_id
            )
            paid_aed = convert_and_quantize_aed(
                paid_amount, payment_currency, payment_exchange_decimal, tenant_id=tenant_id
            )
            if payment_exchange_decimal <= Decimal("0") or paid_aed < Decimal("0"):
                raise ValueError(gettext("مبلغ الدفع لا يمكن أن يكون سالب"))

            sale.paid_amount = paid_amount
            sale.paid_amount_aed = paid_aed
            overpayment_aed = Decimal("0")
            if paid_aed > sale.amount_aed:
                overpayment_aed = paid_aed - sale.amount_aed
                payment_note = f"\n[دفع زائد] مبلغ {overpayment_aed} {sale.base_currency or 'ILS'} سُجّل كرصيد للزبون"
                sale.notes = (sale.notes or "") + payment_note

            base_curr = resolve_tenant_base_currency(tenant_id=tenant_id)
            if payment_currency.upper() != base_curr.upper():
                payment_note = (
                    f"\n[دفعة] {paid_amount} {payment_currency} = {paid_aed} {base_curr} (سعر: {payment_exchange_rate})"
                )
                sale.notes = (sale.notes or "") + payment_note

            if overpayment_aed > Decimal("0"):
                # Cap the sale payment at the invoice amount. For cash the
                # remainder is change handed back at the till (already tracked
                # on the session/shift) — it must NOT become a customer credit
                # with a second debit to the cash GL. Card/bank overpayments
                # remain genuine customer prepayments.
                overpayment_amount = (overpayment_aed / payment_exchange_decimal).quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
                sale_payment_amount = paid_amount - overpayment_amount
                SaleService.create_payment_for_sale(
                    sale=sale,
                    amount=sale_payment_amount,
                    payment_method=payment_data["payment_method"],
                    currency=payment_currency,
                    exchange_rate=payment_data.get("exchange_rate"),
                    reference_number=payment_data.get("reference_number"),
                    cheque_number=payment_data.get("cheque_number"),
                    cheque_date=payment_data.get("cheque_date"),
                    bank_name=payment_data.get("bank_name"),
                    notes=payment_data.get("notes"),
                    rate_source=payment_data.get("rate_source"),
                    rate_fetched_at=payment_data.get("rate_fetched_at"),
                )
                sale.paid_amount = sale_payment_amount
                sale.paid_amount_aed = sale.amount_aed
                if (payment_data.get("payment_method") or "").strip().lower() == "cash":
                    sale.notes = (sale.notes or "") + gettext(
                        f"\n[باقي نقدي] أُعيد {overpayment_aed} نقداً — لا رصيد للزبون"
                    )
                else:
                    SaleService._book_customer_prepayment(
                        sale,
                        overpayment_aed=overpayment_aed,
                        overpayment_amount=overpayment_amount,
                        payment_method=payment_data["payment_method"],
                        payment_currency=payment_currency,
                        payment_exchange_decimal=payment_exchange_decimal,
                    )
            else:
                SaleService.create_payment_for_sale(
                    sale=sale,
                    amount=payment_data["amount"],
                    payment_method=payment_data["payment_method"],
                    currency=payment_currency,
                    exchange_rate=payment_data.get("exchange_rate"),
                    reference_number=payment_data.get("reference_number"),
                    cheque_number=payment_data.get("cheque_number"),
                    cheque_date=payment_data.get("cheque_date"),
                    bank_name=payment_data.get("bank_name"),
                    notes=payment_data.get("notes"),
                    rate_source=payment_data.get("rate_source"),
                    rate_fetched_at=payment_data.get("rate_fetched_at"),
                )

        sale.calculate_totals()
        customer.total_purchases += sale.amount_aed
        customer.update_classification()

        GLService.ensure_core_accounts(tenant_id=tenant_id)

        cogs_total_aed = StockService.calculate_sale_cogs_and_deduct(
            sale, warehouse_id=getattr(sale, "warehouse_id", None)
        )

        ar_account = GLService.get_customer_credit_account(customer, branch_id=sale.branch_id, tenant_id=tenant_id)

        # Promotional discount (Phase 1) — recorded distinctly from the
        # manual discount_amount and posted to CAMPAIGN_DISCOUNT_EXPENSE.
        promo_raw = sale.__dict__.get("promotion_discount_amount")
        promotion_discount = Decimal(str(promo_raw)) if promo_raw else Decimal("0")

        # When prices_include_vat=True, revenue/shipping/discount must be VAT-exclusive for GL balance
        if sale.prices_include_vat:
            tax_rate = Decimal(str(sale.tax_rate)) if sale.tax_rate else Decimal("0")
            if tax_rate > 0:
                divisor = Decimal("1") + (tax_rate / Decimal("100"))
                discount_debit = (sale.discount_amount / divisor).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                promo_debit = (promotion_discount / divisor).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                shipping_credit = (sale.shipping_cost / divisor).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                revenue_credit = (sale.taxable_amount - shipping_credit + discount_debit + promo_debit).quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
            else:
                revenue_credit = sale.subtotal
                shipping_credit = sale.shipping_cost
                discount_debit = sale.discount_amount
                promo_debit = promotion_discount
        else:
            revenue_credit = sale.subtotal
            shipping_credit = sale.shipping_cost
            discount_debit = sale.discount_amount
            promo_debit = promotion_discount

        gl_lines = [
            {
                "account": ar_account,
                "concept_code": GLService.get_customer_credit_concept(customer),
                "debit": sale.total_amount,
                "description": gettext(f"فاتورة {sale.sale_number}"),
            },
            {
                "account": GLService.get_account_code_for_concept(
                    revenue_concept,
                    branch_id=sale.branch_id,
                    tenant_id=tenant_id,
                ),
                "concept_code": revenue_concept,
                "credit": revenue_credit,
                "description": gettext("إيرادات المبيعات"),
            },
        ]

        if shipping_credit > Decimal("0"):
            gl_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "SHIPPING_REVENUE",
                        branch_id=sale.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "SHIPPING_REVENUE",
                    "credit": shipping_credit,
                    "description": gettext("إيرادات الشحن"),
                }
            )

        if discount_debit > Decimal("0"):
            gl_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "SALES_DISCOUNT",
                        branch_id=sale.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "SALES_DISCOUNT",
                    "debit": discount_debit,
                    "description": gettext("خصومات ممنوحة"),
                }
            )

        if promo_debit > Decimal("0"):
            gl_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "CAMPAIGN_DISCOUNT_EXPENSE",
                        branch_id=sale.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "CAMPAIGN_DISCOUNT_EXPENSE",
                    "debit": promo_debit,
                    "description": gettext("خصومات الحملات الترويجية"),
                }
            )

        # The tax actually frozen on the invoice is the source of truth: a
        # later toggle of the tenant VAT posting flag must not leave a posted
        # sale's VAT leg missing (or reverse VAT that was never posted).
        frozen_vat = sale.tax_amount
        if frozen_vat > Decimal("0"):
            if not should_post_vat_gl(tenant_id):
                current_app.logger.info(
                    "VAT posting flag is off, but sale %s carries frozen VAT %s; posting the recorded tax",
                    sale.sale_number,
                    frozen_vat,
                )
            gl_lines.append(
                {
                    "account": GLService.get_account_code_for_concept(
                        "VAT_OUTPUT",
                        branch_id=sale.branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "VAT_OUTPUT",
                    "credit": frozen_vat,
                    "description": gettext("ضرائب مستحقة (VAT Output)"),
                }
            )

        post_or_fail(
            gl_lines,
            description=f"Sale {sale.sale_number}",
            reference_type=GLRef.SALE,
            reference_id=sale.id,
            currency=sale.currency,
            exchange_rate=sale.exchange_rate,
            branch_id=sale.branch_id,
            tenant_id=tenant_id,
        )

        if cogs_total_aed > Decimal("0"):
            # The units leave the shelf's warehouse, so the COGS debit and the
            # inventory credit must land in that warehouse's branch. The
            # invoice header's branch can differ (e.g. a branchless poster),
            # which used to file the issue against the wrong branch books.
            from models import Warehouse

            shelf_warehouse = (
                db.session.get(Warehouse, sale.warehouse_id) if getattr(sale, "warehouse_id", None) else None
            )
            cogs_branch_id = getattr(shelf_warehouse, "branch_id", None) or sale.branch_id
            cogs_lines = [
                {
                    "account": GLService.get_account_code_for_concept(
                        cogs_concept,
                        branch_id=cogs_branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": cogs_concept,
                    "debit": cogs_total_aed,
                    "description": gettext("تكلفة البضاعة المباعة"),
                },
                {
                    "account": GLService.get_account_code_for_concept(
                        "INVENTORY_ASSET",
                        branch_id=cogs_branch_id,
                        tenant_id=tenant_id,
                    ),
                    "concept_code": "INVENTORY_ASSET",
                    "credit": cogs_total_aed,
                    "description": gettext("خصم من المخزون"),
                    "warehouse_id": sale.warehouse_id,
                },
            ]
            post_or_fail(
                cogs_lines,
                description=f"COGS - Sale {sale.sale_number}",
                reference_type=GLRef.SALE_COGS,
                reference_id=sale.id,
                exchange_rate=1.0,
                branch_id=cogs_branch_id,
                tenant_id=tenant_id,
            )
        elif cogs_total_aed == Decimal("0") and any(line.quantity > 0 for line in sale.lines):
            current_app.logger.warning(
                "COGS = 0 for sale %s — stock decreased but no cost recorded. Inventory GL may be overstated.",
                sale.sale_number,
            )

        post_sale_commissions(sale)

        # Statutory e-invoice artifact — pure computation, no network. Fails
        # the whole transaction loudly on error in supported jurisdictions.
        EInvoiceService.generate_for_sale(sale)

        from decimal import Decimal as _D

        customer.apply_sale(_D(str(sale.amount_aed or 0)))

    @staticmethod
    def create_quick_sale(
        customer_id: int,
        product_id: int,
        quantity: float,
        unit_price,
        tenant_id: int | None = None,
        seller_id: int | None = None,
    ):
        """Create a quick sale with single product line (for AI wizard flows).

        Fulfilment goes through :meth:`fulfill_sale`, exactly like a normal
        sale, so stock/COGS, GL, VAT, e-invoice and the customer balance all
        move in the caller's atomic transaction. A sale with no warehouse is
        left unfulfilled (no stock, no GL) rather than posting a half entry.
        """
        from models import Customer, Product, Sale, SaleLine, User, Warehouse

        customer = db.session.get(Customer, customer_id) if customer_id else None
        product = db.session.get(Product, product_id) if product_id else None

        if not customer:
            raise ValueError(gettext("العميل غير موجود"))
        if not product:
            raise ValueError(gettext("المنتج غير موجود"))

        if not seller_id:
            seller = User.query.filter_by(tenant_id=tenant_id, is_active=True).order_by(User.id.asc()).first()
            seller_id = seller.id if seller else 1

        fx_rate = Decimal("1")
        line_total = (Decimal(str(unit_price)) * Decimal(str(quantity))).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_UP
        )

        sale = Sale(
            customer_id=customer.id,
            seller_id=seller_id,
            sale_number=generate_number("S", Sale, "sale_number", tenant_id=tenant_id),
            total_amount=line_total,
            checkout_payment_method="cash",
            amount=line_total,
            amount_aed=line_total,
            currency=resolve_tenant_base_currency(tenant_id=tenant_id),
            exchange_rate=fx_rate,
        )
        if tenant_id:
            sale.tenant_id = tenant_id
        # The statutory rate is a tenant fact, not a wizard input. Resolve it
        # the same way create_sale does so the posted VAT comes from the sale's
        # frozen tax_amount rather than a hard-coded zero.
        try:
            sale.tax_rate = normalize_tax_rate(None, tenant_id) if tenant_id else Decimal("0")
            from utils.tax_settings import get_prices_include_vat

            sale.prices_include_vat = get_prices_include_vat(tenant_id=tenant_id)
        except Exception:
            current_app.logger.warning("Quick sale tax profile resolution failed; using zero VAT", exc_info=True)
            sale.tax_rate = Decimal("0")
            sale.prices_include_vat = False

        wh = Warehouse.query.filter_by(tenant_id=tenant_id, is_active=True).first() if tenant_id else None
        if wh:
            sale.warehouse_id = wh.id
            if getattr(wh, "branch_id", None):
                sale.branch_id = wh.branch_id

        db.session.add(sale)
        db.session.flush()

        # A quick sale has no purchase document behind it. The product's
        # standard cost is the only honest COGS basis (the same one an opening
        # stock receipt values the shelf with); without it the full fulfilment
        # path refuses to post a zero-cost issue.
        try:
            product_cost = Decimal(str(getattr(product, "cost_price", None) or 0))
        except (ValueError, TypeError, InvalidOperation):
            product_cost = Decimal("0")

        sale_line = SaleLine(
            tenant_id=tenant_id,
            sale_id=sale.id,
            product_id=product.id,
            quantity=quantity,
            unit_price=Decimal(str(unit_price)),
            line_total=line_total,
            amount_aed=line_total * fx_rate,
            cost_price=product_cost,
            tax_category=((getattr(product, "tax_category", None) or "standard").strip().lower()),
        )
        db.session.add(sale_line)
        db.session.flush()
        # calculate_totals reads `sale.lines`; make sure the new line is visible
        # even when the session has not refreshed the relationship yet.
        if sale_line not in sale.lines:
            sale.lines.append(sale_line)

        sale.calculate_totals()

        if wh:
            SaleService.fulfill_sale(sale)

        return sale

    @staticmethod
    def has_inventory_posted(sale):
        from models.stock_movement import StockMovement

        query = StockMovement.query.filter_by(
            reference_type=GLRef.SALE,
            reference_id=sale.id,
            movement_type="sale",
        )
        tenant_id = sale.tenant_id if sale is not None else None
        if tenant_id is not None:
            query = query.filter(StockMovement.tenant_id == tenant_id)
        return query.first() is not None

    @staticmethod
    def prepare_split_payments(payments_data, tenant_id=None):
        """Validate split-tender chunks and attach exact base-currency amounts.

        Each chunk keeps its own currency/rate; ``amount_aed`` is computed via
        ``convert_and_quantize_aed`` (0.001 ROUND_HALF_UP) — the single source
        of truth for conversion. Returns a new list of prepared chunk dicts.
        """
        if not payments_data:
            raise ValueError(gettext("قائمة الدفعات فارغة"))
        prepared = []
        for chunk in payments_data:
            if not isinstance(chunk, dict):
                raise ValueError(gettext("بيانات الدفعة غير صالحة"))
            amount = Decimal(str(chunk.get("amount") or "0"))
            if amount <= Decimal("0"):
                raise ValueError(gettext("مبلغ الدفعة يجب أن يكون أكبر من صفر"))
            method = validate_payment_method(chunk.get("payment_method") or chunk.get("method"))
            currency = validate_currency_code(
                chunk.get("currency") or resolve_tenant_base_currency(tenant_id=tenant_id)
            )
            # A missing rate is parity only for a base-currency chunk;
            # otherwise resolve or reject. An invalid rate is rejected.
            rate = SaleService._resolve_missing_exchange_rate(chunk.get("exchange_rate"), currency, tenant_id)
            amount_aed = convert_and_quantize_aed(amount, currency, rate, tenant_id=tenant_id)
            prepared.append(
                {
                    "amount": amount,
                    "payment_method": method,
                    "currency": currency,
                    "exchange_rate": rate,
                    "amount_aed": amount_aed,
                    "reference_number": chunk.get("reference_number"),
                    "cheque_number": chunk.get("cheque_number"),
                    "cheque_date": chunk.get("cheque_date"),
                    "bank_name": chunk.get("bank_name"),
                    "notes": chunk.get("notes"),
                    "rate_source": chunk.get("rate_source"),
                    "rate_fetched_at": chunk.get("rate_fetched_at"),
                }
            )
        return prepared

    @staticmethod
    def _create_split_payments(sale, prepared_payments):
        """Book each prepared tender chunk as its own Payment row + GL posting.

        Chunks are applied against the invoice total in order; any aggregate
        excess is pooled and booked ONCE as a customer prepayment (existing
        overpayment behavior), denominated in the last tender's currency.
        """
        total_paid_aed = sum((p["amount_aed"] for p in prepared_payments), Decimal("0"))
        if total_paid_aed <= Decimal("0"):
            raise ValueError(gettext("مجموع الدفعات يجب أن يكون أكبر من صفر"))

        remaining_aed = Decimal(str(sale.amount_aed or 0))
        for chunk in prepared_payments:
            chunk_aed = chunk["amount_aed"]
            applied_aed = min(chunk_aed, max(remaining_aed, Decimal("0")))
            if applied_aed > Decimal("0"):
                if applied_aed == chunk_aed:
                    applied_amount = chunk["amount"]
                else:
                    applied_amount = (applied_aed / chunk["exchange_rate"]).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP
                    )
                SaleService.create_payment_for_sale(
                    sale=sale,
                    amount=applied_amount,
                    payment_method=chunk["payment_method"],
                    currency=chunk["currency"],
                    exchange_rate=chunk["exchange_rate"],
                    reference_number=chunk.get("reference_number"),
                    cheque_number=chunk.get("cheque_number"),
                    cheque_date=chunk.get("cheque_date"),
                    bank_name=chunk.get("bank_name"),
                    notes=chunk.get("notes"),
                    rate_source=chunk.get("rate_source"),
                    rate_fetched_at=chunk.get("rate_fetched_at"),
                )
            chunk_excess = chunk_aed - applied_aed
            if chunk_excess > Decimal("0"):
                if (chunk["payment_method"] or "").strip().lower() == "cash":
                    # Cash excess is change handed back at the till — record it
                    # for the operator but never as a customer credit.
                    sale.notes = (sale.notes or "") + gettext(
                        f"\n[باقي نقدي] أُعيد {chunk_excess} نقداً — لا رصيد للزبون"
                    )
                else:
                    overpayment_amount = (chunk_excess / chunk["exchange_rate"]).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP
                    )
                    SaleService._book_customer_prepayment(
                        sale,
                        overpayment_aed=chunk_excess,
                        overpayment_amount=overpayment_amount,
                        payment_method=chunk["payment_method"],
                        payment_currency=chunk["currency"],
                        payment_exchange_decimal=chunk["exchange_rate"],
                    )
            remaining_aed -= chunk_aed

    @staticmethod
    def _book_customer_prepayment(
        sale,
        *,
        overpayment_aed,
        overpayment_amount,
        payment_method,
        payment_currency,
        payment_exchange_decimal,
    ):
        """Genuine (non-cash) overpayment: a customer credit with matching GL."""
        sale.notes = (sale.notes or "") + gettext(f"\n[دفع زائد] مبلغ {overpayment_aed} سُجّل كرصيد للزبون")
        from models import Payment

        prepayment = Payment(
            tenant_id=(sale.tenant_id if sale is not None else None),
            payment_number=generate_number(
                "PRE",
                Payment,
                "payment_number",
                branch_id=sale.branch_id,
                tenant_id=(sale.tenant_id if sale is not None else None),
            ),
            payment_type="prepayment",
            direction="incoming",
            customer_id=sale.customer_id,
            amount=overpayment_amount,
            currency=payment_currency,
            exchange_rate=payment_exchange_decimal,
            amount_aed=overpayment_aed,
            payment_method=payment_method,
            payment_confirmed=(payment_method != "cheque"),
            notes=gettext(f"دفع زائد من فاتورة {sale.sale_number}"),
            user_id=sale.seller_id,
            branch_id=sale.branch_id,
        )
        db.session.add(prepayment)
        db.session.flush()
        sale.customer.apply_receipt(overpayment_aed)
        GLService.ensure_core_accounts(tenant_id=sale.tenant_id)
        post_or_fail(
            [
                {
                    "account": GLService.get_payment_debit_account(
                        payment_method, branch_id=sale.branch_id, tenant_id=sale.tenant_id
                    ),
                    "concept_code": GLService.get_payment_debit_concept(payment_method),
                    "debit": overpayment_amount,
                    "description": gettext(f"دفع زائد - {sale.sale_number}"),
                },
                {
                    "account": GLService.get_customer_credit_account(
                        sale.customer, branch_id=sale.branch_id, tenant_id=sale.tenant_id
                    ),
                    "concept_code": GLService.get_customer_credit_concept(sale.customer),
                    "credit": overpayment_amount,
                    "description": gettext(f"سلفة عميل - {sale.sale_number}"),
                },
            ],
            description=f"Customer prepayment {sale.sale_number}",
            reference_type=GLRef.PAYMENT,
            reference_id=prepayment.id,
            currency=payment_currency,
            exchange_rate=payment_exchange_decimal,
            branch_id=sale.branch_id,
            tenant_id=sale.tenant_id,
        )

    @staticmethod
    def _book_overpayment_prepayment(sale, excess_aed, chunk):
        """Single aggregate prepayment for split-tender overpayment.

        A cash chunk's excess is change returned, not a customer credit.
        """
        if (chunk.get("payment_method") or "").strip().lower() == "cash":
            sale.notes = (sale.notes or "") + gettext(f"\n[باقي نقدي] أُعيد {excess_aed} نقداً — لا رصيد للزبون")
            return
        overpayment_amount = (excess_aed / chunk["exchange_rate"]).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        payment_note = f"\n[دفع زائد] مبلغ {excess_aed} {sale.base_currency or 'ILS'} سُجّل كرصيد للزبون"
        sale.notes = (sale.notes or "") + payment_note

        from models import Payment
        from services.document_sequence_service import DocumentSequenceService

        prepayment = Payment(
            tenant_id=(sale.tenant_id if sale is not None else None),
            payment_number=DocumentSequenceService.next_number(
                tenant_id=(sale.tenant_id if sale is not None else None),
                code="payment",
            ),
            payment_type="prepayment",
            direction="incoming",
            customer_id=sale.customer_id,
            amount=overpayment_amount,
            currency=chunk["currency"],
            exchange_rate=chunk["exchange_rate"],
            amount_aed=excess_aed,
            payment_method=chunk["payment_method"],
            payment_confirmed=(chunk["payment_method"] != "cheque"),
            notes=gettext(f"دفع زائد من فاتورة {sale.sale_number}"),
            user_id=sale.seller_id,
            branch_id=sale.branch_id,
        )
        db.session.add(prepayment)
        db.session.flush()
        sale.customer.apply_receipt(Decimal(str(excess_aed or 0)))
        # Mirror the cash and the customer advance into the GL (see the
        # single-payment prepayment path) so the till and the books agree.
        GLService.ensure_core_accounts(tenant_id=sale.tenant_id)
        post_or_fail(
            [
                {
                    "account": GLService.get_payment_debit_account(
                        chunk["payment_method"],
                        branch_id=sale.branch_id,
                        tenant_id=sale.tenant_id,
                    ),
                    "concept_code": GLService.get_payment_debit_concept(chunk["payment_method"]),
                    "debit": overpayment_amount,
                    "description": gettext(f"دفع زائد - {sale.sale_number}"),
                },
                {
                    "account": GLService.get_customer_credit_account(
                        sale.customer,
                        branch_id=sale.branch_id,
                        tenant_id=sale.tenant_id,
                    ),
                    "concept_code": GLService.get_customer_credit_concept(sale.customer),
                    "credit": overpayment_amount,
                    "description": gettext(f"سلفة عميل - {sale.sale_number}"),
                },
            ],
            description=f"Customer prepayment {sale.sale_number}",
            reference_type=GLRef.PAYMENT,
            reference_id=prepayment.id,
            currency=chunk["currency"],
            exchange_rate=chunk["exchange_rate"],
            branch_id=sale.branch_id,
            tenant_id=sale.tenant_id,
        )

    @staticmethod
    def create_payment_for_sale(
        sale,
        amount,
        payment_method,
        currency=None,
        exchange_rate=1.0,
        reference_number=None,
        cheque_number=None,
        cheque_date=None,
        bank_name=None,
        notes=None,
        rate_source=None,
        rate_fetched_at=None,
    ):
        """
        Create a payment for a sale with proper validations
        Uses Decimal for accurate financial calculations
        """
        from datetime import datetime

        # Validate payment amount
        amount_decimal = Decimal(str(amount))
        if amount_decimal <= Decimal("0"):
            raise ValueError("مبلغ الدفع يجب أن يكون أكبر من صفر")

        payment_method = validate_payment_method(payment_method)
        _payment_tenant_id = sale.tenant_id if sale is not None else None
        if not currency:
            currency = resolve_tenant_base_currency(tenant_id=_payment_tenant_id)
        currency = validate_currency_code(currency)

        # Validate cheque details if payment method is cheque
        if payment_method == "cheque":
            if not cheque_number:
                raise ValueError("⚠️ رقم الشيك مطلوب عند الدفع بشيك.\n💡 أدخل رقم الشيك وتاريخ الاستحقاق واسم البنك.")
            if not cheque_date:
                raise ValueError("⚠️ تاريخ الاستحقاق مطلوب للشيك.\n💡 حدد تاريخ صرف الشيك من البنك.")
            if not bank_name:
                raise ValueError("⚠️ اسم البنك مطلوب للشيك.\n💡 أدخل اسم البنك المسحوب عليه الشيك.")

            # Convert cheque_date to date object if it's a string
            if isinstance(cheque_date, str):
                try:
                    cheque_date = datetime.strptime(cheque_date, "%Y-%m-%d").date()
                except ValueError:
                    raise ValueError(gettext("تاريخ الشيك غير صالح"))

        payment_number = generate_number(
            "PAY",
            Payment,
            "payment_number",
            branch_id=sale.branch_id,
            tenant_id=(sale.tenant_id if sale is not None else None),
        )

        # Calculate base amount using centralized utility. A missing rate is
        # parity ONLY for a base-currency payment; for a non-base payment it
        # must be resolved or rejected, never silently treated as 1.
        exchange_rate_decimal = SaleService._resolve_missing_exchange_rate(exchange_rate, currency, _payment_tenant_id)
        amount_aed = convert_and_quantize_aed(
            amount_decimal, currency, exchange_rate_decimal, tenant_id=_payment_tenant_id
        )

        # A tenant-wide poster (no branch on the document) still hits a drawer
        # that exists under exactly one branch. The posting validator requires
        # the entry's branch to match the account's, so stamp the money's own
        # branch on the payment and the entry - the same rule the
        # receipt/payment voucher paths already apply. With more than one
        # candidate drawer the helper returns None and the resolver refuses
        # loudly instead of guessing.
        payment_tenant_id = sale.tenant_id if sale is not None else None
        effective_branch_id = sale.branch_id
        if payment_method != "cheque":
            _concept = GLService.get_payment_debit_concept(payment_method)
            _kind = "cash" if _concept == "CASH" else "bank"
            effective_branch_id = (
                GLService.resolve_liquidity_branch(_kind, branch_id=sale.branch_id, tenant_id=payment_tenant_id)
                or sale.branch_id
            )

        payment = Payment(
            tenant_id=(sale.tenant_id if sale is not None else None),
            payment_number=payment_number,
            payment_type=canonical_payment_type("sale_payment"),
            sale_id=sale.id,
            # A customer settling an invoice is money coming in. Without
            # this the column default ("outgoing") applies at INSERT and
            # the payment reads as money leaving the business.
            #
            # Payment._validate_payment_direction does not catch it: that
            # runs when sale_id is assigned, at which point self.direction
            # is still None because the default is applied by the INSERT,
            # not by the constructor.
            #
            # The GL posting was never affected - it keys off
            # payment_method - which is why this stayed hidden. The
            # customer statement keys off direction, so a fully paid
            # invoice showed the customer owing double.
            direction="incoming",
            customer_id=sale.customer_id,
            amount=amount_decimal,
            currency=currency,
            exchange_rate=exchange_rate_decimal,
            rate_source=rate_source,
            rate_fetched_at=rate_fetched_at,
            amount_aed=amount_aed,
            payment_method=payment_method,
            payment_confirmed=(payment_method != "cheque"),
            confirmation_date=(None if payment_method == "cheque" else datetime.now(UTC)),
            reference_number=reference_number,
            cheque_number=cheque_number,
            cheque_date=cheque_date,
            bank_name=bank_name,
            notes=notes,
            user_id=sale.seller_id,
            branch_id=effective_branch_id,
        )

        db.session.add(payment)
        db.session.flush()

        # إنشاء سجل الشيك إذا كانت طريقة الدفع شيك
        if payment_method == "cheque" and cheque_number:
            from models import Cheque

            cheque = Cheque(
                tenant_id=(sale.tenant_id if sale is not None else None),
                branch_id=sale.branch_id,
                cheque_number=cheque_number,
                cheque_bank_number=cheque_number,  # نفس رقم الشيك
                cheque_type="incoming",
                customer_id=sale.customer_id,
                amount=amount_decimal,
                currency=currency,
                exchange_rate=exchange_rate_decimal,
                amount_aed=amount_aed,
                issue_date=sale.sale_date.date(),  # تاريخ الإصدار = تاريخ الفاتورة
                due_date=cheque_date,  # تاريخ الاستحقاق
                bank_name=bank_name,
                status="pending",
                notes=notes,
            )
            db.session.add(cheque)
            db.session.flush()

            # ربط الشيك بالدفعة
            payment.cheque_id = cheque.id

        # GL Integration for Payment
        try:
            GLService.ensure_core_accounts(tenant_id=(sale.tenant_id if sale is not None else None))

            if payment_method == "cheque":
                debit_account = GLService.get_account_code_for_concept(
                    "CHEQUES_UNDER_COLLECTION",
                    branch_id=sale.branch_id,
                    tenant_id=(sale.tenant_id if sale is not None else None),
                )
                debit_concept = "CHEQUES_UNDER_COLLECTION"
            else:
                debit_account = GLService.get_payment_debit_account(
                    payment_method,
                    branch_id=effective_branch_id,
                    tenant_id=(sale.tenant_id if sale is not None else None),
                )
                debit_concept = GLService.get_payment_debit_concept(payment_method)
            credit_account = GLService.get_customer_credit_account(
                sale.customer,
                branch_id=effective_branch_id,
                tenant_id=(sale.tenant_id if sale is not None else None),
            )

            post_or_fail(
                [
                    {
                        "account": debit_account,
                        "concept_code": debit_concept,
                        "debit": amount_decimal,
                        "description": f"Payment for Sale {sale.sale_number} ({payment_method})",
                    },
                    {
                        "account": credit_account,
                        "concept_code": GLService.get_customer_credit_concept(sale.customer),
                        "credit": amount_decimal,
                        "description": f"Payment Received {payment.payment_number}",
                    },
                ],
                description=f"Payment {payment.payment_number}",
                reference_type=GLRef.PAYMENT,
                reference_id=payment.id,
                currency=currency,
                exchange_rate=exchange_rate_decimal,
                branch_id=effective_branch_id,
                tenant_id=(sale.tenant_id if sale is not None else None),
            )
        except Exception as e:
            current_app.logger.error(f"GL posting failed for payment: {e}")
            raise
        from decimal import Decimal as _D

        sale.customer.apply_receipt(_D(str(amount_aed or 0)))
        sale.recalculate_payment_status()
        # Unrealized revaluation may only be unwound on FULL settlement — a
        # partial payment at a different rate must keep the open balance
        # revalued, otherwise the remaining receivable reverts to its base.
        fully_settled = Decimal(str(sale.balance_due or 0)) <= Decimal("0.001")
        db.session.flush()

        # FX Gain/Loss auto-posting (same currency different rate, or final cross-currency settlement)
        # الشيكات غير المؤكدة تُستثنى — فروقاتها تُرحّل عند التحصيل عبر مسار الشيك.
        if payment.payment_confirmed and currency and amount_decimal > 0:
            sale_rate = Decimal(str(sale.exchange_rate or 1))
            sale_currency = str(getattr(sale, "currency", "") or "").upper()
            pay_currency = str(currency or "").upper()
            expected_aed = None
            if sale_currency == pay_currency:
                if sale_rate != exchange_rate_decimal:
                    expected_aed = convert_and_quantize_aed(
                        amount_decimal, currency, sale_rate, tenant_id=(sale.tenant_id if sale is not None else None)
                    )
            else:
                # تسوية متقاطعة العملات: لا فروقات على الدفعات الجزئية — الفرق
                # يبقى في الرصيد المفتوح ويُحسب عند الإقفال النهائي كفرق بين
                # القيمة الفعلية للدفعة والرصيد الدفتري المتبقي قبلها (غير المصفّر).
                paid_incl_current = Decimal("0")
                for p in getattr(sale, "payments", None) or []:
                    if getattr(p, "payment_confirmed", True):
                        paid_incl_current += Decimal(str(getattr(p, "amount_aed", 0) or 0))
                returns_total = Decimal("0")
                for ret in getattr(sale, "returns", None) or []:
                    if getattr(ret, "status", "approved") in ["approved", "completed"]:
                        returns_total += Decimal(str(getattr(ret, "amount_aed", 0) or 0))
                booked_aed = Decimal(str(getattr(sale, "amount_aed", 0) or 0))
                open_before = (booked_aed - paid_incl_current - returns_total + amount_aed).quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
                if open_before > 0:
                    remaining_after = (open_before - amount_aed).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                    if remaining_after <= Decimal("0.01"):
                        expected_aed = open_before
            if expected_aed is not None:
                fx_diff = (amount_aed - expected_aed).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                if abs(fx_diff) > Decimal("0.01"):
                    # Reverse unrealized revaluation only when the invoice is
                    # fully settled; partial settlement keeps the open balance
                    # revalued and realizes only the paid portion's difference.
                    if fully_settled:
                        from services.fx_revaluation_service import reverse_sale_revaluation

                        reverse_sale_revaluation(sale.id, tenant_id=(sale.tenant_id if sale is not None else None))
                    try:
                        # Use the sale's own receivable control account; a
                        # partner/merchant invoice must not post its FX leg to
                        # the generic AR account.
                        receivable_concept = GLService.get_customer_credit_concept(sale.customer)
                        receivable_account = GLService.get_customer_credit_account(
                            sale.customer,
                            branch_id=sale.branch_id,
                            tenant_id=(sale.tenant_id if sale is not None else None),
                        )
                        fx_lines = []
                        if fx_diff > 0:
                            fx_lines = [
                                {
                                    "account": receivable_account,
                                    "concept_code": receivable_concept,
                                    "debit": fx_diff,
                                    "description": f"FX Gain Adjustment - Payment {payment.payment_number}",
                                },
                                {
                                    "account": GLService.get_account_code_for_concept(
                                        "FX_GAIN",
                                        branch_id=sale.branch_id,
                                        tenant_id=(sale.tenant_id if sale is not None else None),
                                    ),
                                    "concept_code": "FX_GAIN",
                                    "credit": fx_diff,
                                    "description": f"FX Gain - Payment {payment.payment_number}",
                                },
                            ]
                        else:
                            fx_lines = [
                                {
                                    "account": GLService.get_account_code_for_concept(
                                        "FX_LOSS",
                                        branch_id=sale.branch_id,
                                        tenant_id=(sale.tenant_id if sale is not None else None),
                                    ),
                                    "concept_code": "FX_LOSS",
                                    "debit": abs(fx_diff),
                                    "description": f"FX Loss - Payment {payment.payment_number}",
                                },
                                {
                                    "account": receivable_account,
                                    "concept_code": receivable_concept,
                                    "credit": abs(fx_diff),
                                    "description": f"FX Loss Adjustment - Payment {payment.payment_number}",
                                },
                            ]
                        post_or_fail(
                            fx_lines,
                            description=f"FX Gain/Loss - Payment {payment.payment_number}",
                            # A distinct reference type and idempotency key keep
                            # the FX leg separate from the payment's main leg.
                            reference_type=GLRef.FX_GAIN_LOSS,
                            reference_id=payment.id,
                            currency=get_system_default_currency(),
                            exchange_rate=1.0,
                            branch_id=sale.branch_id,
                            tenant_id=(sale.tenant_id if sale is not None else None),
                            idempotency_key="realized-fx",
                        )
                        # The sub-ledger credits the full base amount received
                        # (matching the statement); the FX leg stays in P&L.
                    except Exception as fx_err:
                        current_app.logger.exception(
                            "FX auto-posting failed for payment %s: %s",
                            payment.payment_number,
                            fx_err,
                        )
                        raise

        return payment

    @staticmethod
    def cancel_sale(sale):
        if sale.status == "cancelled":
            raise ValueError(gettext("الفاتورة ملغاة بالفعل"))

        # A sale with a non-rejected return has already reversed its revenue,
        # COGS and partner commissions proportionally; cancelling it too would
        # reverse the commission leg a second time. Use the return flow only.
        from models import ProductReturn

        has_returns_count = (
            ProductReturn.query.filter_by(sale_id=sale.id, tenant_id=sale.tenant_id)
            .filter(ProductReturn.status != "rejected")
            .count()
        )
        has_returns = isinstance(has_returns_count, int) and has_returns_count > 0
        if has_returns:
            raise ValueError(gettext("لا يمكن إلغاء فاتورة لها مرتجعات — استخدم مسار المرتجع فقط."))

        from models import Payment

        confirmed_payments = Payment.query.filter_by(
            sale_id=sale.id,
            payment_confirmed=True,
        ).count()
        if confirmed_payments > 0:
            raise ValueError(gettext("لا يمكن إلغاء فاتورة لها دفعات مؤكدة. قم بإلغاء الدفعات أولاً."))

        # Reject any pending payments/cheques linked to this sale
        pending_payments = Payment.query.filter_by(
            sale_id=sale.id,
            payment_confirmed=False,
        ).all()
        for pmt in pending_payments:
            if pmt.cheque_id:
                from models import Cheque
                from services.cheque_service import process_cheque_cancel

                cheque = db.session.get(Cheque, pmt.cheque_id)
                if cheque and cheque.status not in ["cancelled", "bounced"]:
                    process_cheque_cancel(cheque, reason=gettext(f"إلغاء فاتورة {sale.sale_number}"))
            pmt.reject_payment(gettext(f"إلغاء فاتورة {sale.sale_number}"))

        customer = sale.customer

        # عكس رصيد العميل وإحصائيات الشراء
        if customer:
            from decimal import Decimal as _D

            amount_aed = _D(str(sale.amount_aed or 0))
            customer.adjust_balance(+amount_aed)
            customer.total_purchases = max((customer.total_purchases or _D("0")) - amount_aed, _D("0"))
            customer.update_classification()

        sale.status = "cancelled"

        if SaleService.has_inventory_posted(sale):
            StockService.reverse_sale(sale)

            # Reverse GL Entry for Sale (Revenue & AR)
            try:
                GLService.reverse_entry(
                    reference_type=GLRef.SALE,
                    reference_id=sale.id,
                    description=f"Reverse Sale {sale.sale_number} (Cancelled)",
                    tenant_id=(sale.tenant_id if sale is not None else None),
                )
                GLService.reverse_entry(
                    reference_type=GLRef.SALE_COGS,
                    reference_id=sale.id,
                    description=f"Reverse COGS {sale.sale_number} (Cancelled)",
                    tenant_id=(sale.tenant_id if sale is not None else None),
                )
                GLService.reverse_entry(
                    reference_type=GLRef.PARTNER_COMMISSION,
                    reference_id=sale.id,
                    description=f"Reverse Partner Commissions {sale.sale_number} (Cancelled)",
                    tenant_id=(sale.tenant_id if sale is not None else None),
                )
            except Exception as _e:
                current_app.logger.exception("GL reversal failed for cancelled sale %s", sale.sale_number)
                raise ValueError(gettext(f"فشل عكس القيد المحاسبي: {_e}")) from _e

            # The commission GL leg was reversed above; the partner ledger and
            # cached balance were credited at sale time and must be reversed
            # with it, or the partner statement keeps a commission the books
            # no longer owe.
            from services.commission_gl_service import (
                reverse_partner_commissions,
                sale_commission_reversal_amounts,
            )

            reverse_partner_commissions(
                sale.tenant_id,
                sale_commission_reversal_amounts(sale),
                reference_type="sale_cancel_commission",
                reference_id=sale.id,
                notes=gettext(f"إلغاء فاتورة {sale.sale_number}"),
            )

        # إعادة حساب حالة الدفع بعد الإلغاء — الحالة "ملغي" تُثبّت صراحةً حتى
        # لا تعيد أي عملية دفع لاحقة حسابها كفاتورة مفتوحة.
        sale.payment_status = "cancelled"
        sale.recalculate_payment_status()

        try:
            db.session.flush()
        except Exception:
            current_app.logger.exception("Cancel sale flush failed for %s", sale.sale_number)
            raise

        current_app.logger.info(f"Sale cancelled: {sale.sale_number}")

    @staticmethod
    def update_payment_status(sale):
        """
        Update payment status for a sale.
        Delegates to the canonical recalculate_payment_status() which correctly
        accounts for pending cheques, confirmed-only payments, and returns.
        """
        sale.recalculate_payment_status()
        try:
            db.session.flush()
        except Exception:
            current_app.logger.exception("Payment status update flush failed for %s", sale.sale_number)
            raise

    # ─── Route-facing scoped fetches ───

    @staticmethod
    def list_active_users(tenant_id=None):
        """Active users of a tenant (sales-rep picker); empty list without a tenant."""
        from models import User

        return User.query.filter_by(tenant_id=tenant_id, is_active=True).all() if tenant_id else []

    @staticmethod
    def list_archived_sale_records(tenant_id=None, limit=500):
        """Archived sales records, newest first, optionally tenant-scoped."""
        from models import ArchivedRecord

        query = db.session.query(ArchivedRecord).filter(ArchivedRecord.table_name == "sales")
        if tenant_id is not None:
            query = query.filter(ArchivedRecord.tenant_id == tenant_id)
        return query.order_by(ArchivedRecord.archived_at.desc()).limit(limit).all()

    @staticmethod
    def get_archived_sale_record(record_id, tenant_id=None):
        """Fetch a single archived sales record (or None)."""
        from models import ArchivedRecord

        query = ArchivedRecord.query.filter_by(table_name="sales", record_id=record_id)
        if tenant_id is not None:
            query = query.filter(ArchivedRecord.tenant_id == tenant_id)
        return query.first()

    @staticmethod
    def count_sale_payments(sale_id, tenant_id=None):
        """Number of payment rows linked to a sale (tenant-scoped)."""
        from models import Payment

        return Payment.query.filter_by(sale_id=sale_id, tenant_id=tenant_id).count()

    @staticmethod
    def count_sale_cheques(sale_id, tenant_id=None):
        """Number of cheque rows linked to a sale (tenant-scoped)."""
        from models import Cheque

        return Cheque.query.filter_by(sale_id=sale_id, tenant_id=tenant_id).count()
