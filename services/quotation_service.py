from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask_babel import gettext
from werkzeug.exceptions import NotFound

from extensions import db
from models import Quotation, QuotationLine
from utils.helpers import generate_number


class QuotationService:
    @staticmethod
    def _line_amounts(qty, price, disc, tax, prices_include_vat):
        """Return (net, tax, gross) for one quotation line.

        A VAT-inclusive price already contains the tax: adding the tax again
        overstates the quotation and the sale converted from it.
        """
        gross_or_net = qty * price * (Decimal("1") - disc / Decimal("100"))
        rate = tax / Decimal("100")
        if prices_include_vat:
            tax_amt = gross_or_net * tax / (Decimal("100") + tax) if tax else Decimal("0")
            net = gross_or_net - tax_amt
            return net, tax_amt, gross_or_net
        tax_amt = gross_or_net * rate
        return gross_or_net, tax_amt, gross_or_net + tax_amt

    @staticmethod
    def _tid(user):
        from utils.tenanting import get_active_tenant_id

        return get_active_tenant_id(user)

    @staticmethod
    def _coerce_fk(value):
        """Normalise a form-supplied foreign key to the int used by the ORM."""
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            # Keep the original invalid value so the existing validation path
            # reports it; do not silently invent an id.
            return value

    @staticmethod
    def _product_id(value):
        """A line must name a real product; an empty id is a refusal, not a crash."""
        try:
            product_id = int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(gettext("اختر منتجاً لكل بند في عرض السعر.")) from exc
        if product_id <= 0:
            raise ValueError(gettext("اختر منتجاً لكل بند في عرض السعر."))
        return product_id

    @staticmethod
    def _decimal(value, default="0", *, field="قيمة"):
        """Parse a form number into a finite Decimal or refuse with a message.

        ``Decimal('')`` raises ``decimal.ConversionSyntax`` - an
        ``ArithmeticError``, not a ``ValueError`` - so an empty numeric field
        used to escape the route's business-error handling as a 500.
        """
        raw = default if value in (None, "") else value
        try:
            number = Decimal(str(raw).strip())
        except (ArithmeticError, ValueError, TypeError) as exc:
            raise ValueError(gettext("القيمة الرقمية غير صالحة: %(field)s", field=field)) from exc
        if not number.is_finite():
            raise ValueError(gettext("القيمة الرقمية غير صالحة: %(field)s", field=field))
        return number

    @classmethod
    def create_quotation(cls, data, user):
        tid = cls._tid(user)
        from utils.currency_utils import resolve_tenant_base_currency

        _tenant_base = resolve_tenant_base_currency(tenant_id=tid)
        q = Quotation(
            tenant_id=tid,
            quotation_number=generate_number("QT", Quotation, "quotation_number", tenant_id=tid),
            customer_id=int(data["customer_id"]),
            # Form data arrives as strings. Coerce foreign keys to the same
            # integer type as the ORM columns and the branch scope: with
            # expire_on_commit=False a stray '2' would survive in the identity
            # map and fail the `q.branch_id != branch_id` check on redirect.
            branch_id=cls._coerce_fk(data.get("branch_id")),
            warehouse_id=cls._coerce_fk(data.get("warehouse_id")),
            quotation_date=datetime.now(UTC).date(),
            expiry_date=data.get("expiry_date"),
            status="draft",
            notes=data.get("notes"),
            terms=data.get("terms"),
            currency=data.get("currency") or _tenant_base,
            exchange_rate=cls._decimal(data.get("exchange_rate"), "1", field="exchange_rate"),
            base_currency=data.get("base_currency") or _tenant_base,
            prices_include_vat=bool(data.get("prices_include_vat")),
            created_by=user.id,
        )
        db.session.add(q)
        db.session.flush()

        for line_data in data.get("lines", []):
            qty = cls._decimal(line_data.get("quantity"), "1", field="quantity")
            price = cls._decimal(line_data.get("unit_price"), "0", field="unit_price")
            disc = cls._decimal(line_data.get("discount_percent"), "0", field="discount_percent")
            tax = cls._decimal(line_data.get("tax_rate"), "0", field="tax_rate")
            _net, _tax_amt, line_total = cls._line_amounts(qty, price, disc, tax, bool(data.get("prices_include_vat")))
            line = QuotationLine(
                tenant_id=tid,
                quotation_id=q.id,
                product_id=cls._product_id(line_data.get("product_id")),
                description=line_data.get("description", ""),
                quantity=qty,
                unit_price=price,
                discount_percent=disc,
                tax_rate=tax,
                line_total=line_total,
                amount_aed=line_total * cls._decimal(data.get("exchange_rate"), "1", field="exchange_rate"),
                sort_order=line_data.get("sort_order", 0),
            )
            db.session.add(line)

        db.session.flush()
        cls._recalculate_totals(q)
        return q

    @classmethod
    def update_quotation(cls, quotation, data):
        if quotation.status not in ("draft",):
            raise ValueError(gettext("فقط المسودات يمكن تعديلها."))

        for field in (
            "customer_id",
            "branch_id",
            "warehouse_id",
            "notes",
            "terms",
            "currency",
            "exchange_rate",
            "base_currency",
            "prices_include_vat",
            "expiry_date",
        ):
            if field in data:
                if field in ("customer_id", "branch_id", "warehouse_id"):
                    val = data.get(field)
                    setattr(quotation, field, int(val) if val else None)
                elif field in ("exchange_rate",):
                    setattr(quotation, field, cls._decimal(data.get(field), "1", field=field))
                elif field == "prices_include_vat":
                    setattr(quotation, field, bool(data.get(field)))
                else:
                    setattr(quotation, field, data.get(field))

        if "lines" in data:
            for line in list(quotation.lines):
                quotation.lines.remove(line)
            db.session.flush()

            for line_data in data.get("lines", []):
                qty = cls._decimal(line_data.get("quantity"), "1", field="quantity")
                price = cls._decimal(line_data.get("unit_price"), "0", field="unit_price")
                disc = cls._decimal(line_data.get("discount_percent"), "0", field="discount_percent")
                tax = cls._decimal(line_data.get("tax_rate"), "0", field="tax_rate")
                _net, _tax_amt, line_total = cls._line_amounts(
                    qty, price, disc, tax, bool(quotation.prices_include_vat)
                )
                line = QuotationLine(
                    tenant_id=quotation.tenant_id,
                    quotation_id=quotation.id,
                    product_id=cls._product_id(line_data.get("product_id")),
                    description=line_data.get("description", ""),
                    quantity=qty,
                    unit_price=price,
                    discount_percent=disc,
                    tax_rate=tax,
                    line_total=line_total,
                    amount_aed=line_total * cls._decimal(quotation.exchange_rate, "1", field="exchange_rate"),
                    sort_order=line_data.get("sort_order", 0),
                )
                quotation.lines.append(line)
                db.session.add(line)

        db.session.flush()
        cls._recalculate_totals(quotation)
        return quotation

    @classmethod
    def send_quotation(cls, quotation):
        if quotation.status != "draft":
            raise ValueError(gettext("فقط المسودات يمكن إرسالها."))
        quotation.status = "sent"
        db.session.flush()
        return quotation

    @classmethod
    def accept_quotation(cls, quotation):
        if quotation.status != "sent":
            raise ValueError(gettext("عرض الأسعار يجب أن يكون مرسلاً للقبول."))
        if quotation.is_expired:
            raise ValueError(gettext("عرض الأسعار منتهي الصلاحية."))
        quotation.status = "accepted"
        db.session.flush()
        return quotation

    @classmethod
    def reject_quotation(cls, quotation):
        if quotation.status not in ("sent",):
            raise ValueError(gettext("عرض الأسعار يجب أن يكون مرسلاً للرفض."))
        quotation.status = "rejected"
        db.session.flush()
        return quotation

    @classmethod
    def convert_to_sale(cls, quotation, user):
        if quotation.status != "accepted":
            raise ValueError(gettext("فقط عروض الأسعار المقبولة يمكن تحويلها."))
        if quotation.sale_id:
            raise ValueError(gettext("تم تحويل هذا العرض مسبقاً."))
        # is_expired only applies to draft/sent quotations. An accepted quote
        # can expire between acceptance and conversion, so check its date here.
        if quotation.expiry_date and datetime.now(UTC).date() > quotation.expiry_date:
            raise ValueError(gettext("عرض الأسعار منتهي الصلاحية."))

        # Conversion produces a draft, not a reservation. When a warehouse is
        # selected, reject already-unfulfillable quantities, but still enforce
        # stock at fulfillment because it may change after this check.
        cls._assert_warehouse_stock(quotation, user)

        from models import Sale, SaleLine

        sale = Sale(
            tenant_id=quotation.tenant_id,
            sale_number=generate_number("SALE", Sale, "sale_number", tenant_id=quotation.tenant_id),
            customer_id=quotation.customer_id,
            seller_id=user.id,
            warehouse_id=quotation.warehouse_id,
            branch_id=quotation.branch_id,
            sale_date=datetime.now(UTC),
            subtotal=quotation.subtotal,
            discount_amount=quotation.discount_amount,
            tax_rate=quotation.tax_rate,
            tax_amount=quotation.tax_amount,
            total_amount=quotation.total_amount,
            amount=quotation.total_amount,
            currency=quotation.currency,
            exchange_rate=quotation.exchange_rate,
            base_currency=quotation.base_currency,
            amount_aed=quotation.amount_aed,
            prices_include_vat=quotation.prices_include_vat,
            notes=quotation.notes,
            status="draft",
        )
        db.session.add(sale)
        db.session.flush()

        for q_line in quotation.lines:
            s_line = SaleLine(
                tenant_id=quotation.tenant_id,
                sale_id=sale.id,
                product_id=q_line.product_id,
                quantity=q_line.quantity,
                unit_price=q_line.unit_price,
                discount_percent=q_line.discount_percent,
                line_total=q_line.line_total,
                amount_aed=q_line.amount_aed,
            )
            db.session.add(s_line)

        quotation.status = "converted_to_sale"
        quotation.sale_id = sale.id
        db.session.flush()
        return sale

    @staticmethod
    def _assert_warehouse_stock(quotation, user):
        """Reject a conversion whose selected warehouse cannot cover it."""
        if quotation.warehouse_id is None:
            return

        from services.stock_service import StockService
        from utils.branching import get_accessible_warehouses_query

        warehouse = (
            get_accessible_warehouses_query(user)
            .filter_by(id=quotation.warehouse_id, tenant_id=quotation.tenant_id)
            .first()
        )
        if warehouse is None:
            raise ValueError(gettext("المستودع المحدد غير متاح."))

        quantities = {}
        for line in quotation.lines:
            quantities[line.product_id] = quantities.get(line.product_id, Decimal("0")) + Decimal(
                str(line.quantity or 0)
            )
        for product_id, required in quantities.items():
            available = StockService.get_product_stock(product_id, warehouse_id=quotation.warehouse_id, user=user)
            if Decimal(str(available or 0)) < required:
                raise ValueError(
                    gettext(f"المخزون غير كافٍ لتحويل العرض: منتج #{product_id} مطلوب {required} والمتاح {available}.")
                )

    @classmethod
    def duplicate_quotation(cls, quotation, user):
        data = {
            "customer_id": quotation.customer_id,
            "branch_id": quotation.branch_id,
            "warehouse_id": quotation.warehouse_id,
            "notes": quotation.notes,
            "terms": quotation.terms,
            "currency": quotation.currency,
            "exchange_rate": Decimal(str(quotation.exchange_rate or 1)),
            "base_currency": quotation.base_currency,
            "prices_include_vat": quotation.prices_include_vat,
            "lines": [
                {
                    "product_id": line.product_id,
                    "description": line.description,
                    "quantity": Decimal(str(line.quantity or 0)),
                    "unit_price": Decimal(str(line.unit_price or 0)),
                    "discount_percent": Decimal(str(line.discount_percent or 0)),
                    "tax_rate": Decimal(str(line.tax_rate or 0)),
                    "sort_order": line.sort_order,
                }
                for line in quotation.lines
            ],
        }
        return cls.create_quotation(data, user)

    @classmethod
    def get_quotation(cls, quotation_id, tenant_id=None, branch_id=None):
        # A quotation that does not exist - or belongs to another tenant - is a
        # 404, not a ValueError. Every route in routes/quotations.py calls this
        # *outside* its try block, because the redirect afterwards needs q.id, so
        # raising ValueError here escaped every one of them as a 500. The routes
        # catch ValueError for form validation and would have swallowed a 404
        # anyway, so the raise is deliberately not a ValueError: NotFound is an
        # HTTPException, so it propagates past those handlers as a clean 404.
        #
        # NotFound rather than flask.abort(404) because services/ must not import
        # HTTP helpers (G4-ARCH). The two are the same thing - abort(404) *raises*
        # NotFound - so this changes nothing an HTTP client can observe.
        q = db.session.get(Quotation, quotation_id)
        if not q:
            raise NotFound(description=gettext("عرض السعر غير موجود."))
        if tenant_id and q.tenant_id != tenant_id:
            raise NotFound(description=gettext("عرض السعر غير موجود."))
        if branch_id is not None and q.branch_id != branch_id:
            raise NotFound(description=gettext("عرض السعر غير موجود."))
        return q

    @classmethod
    def list_quotations(cls, tenant_id, filters=None, branch_id=None):
        q = Quotation.query.filter_by(tenant_id=tenant_id)
        if branch_id is not None:
            q = q.filter(Quotation.branch_id == branch_id)
        if filters:
            if filters.get("status"):
                q = q.filter_by(status=filters["status"])
            if filters.get("customer_id"):
                import contextlib

                with contextlib.suppress(TypeError, ValueError):
                    q = q.filter_by(customer_id=int(filters["customer_id"]))
        return q.order_by(Quotation.created_at.desc()).all()

    @classmethod
    def _recalculate_totals(cls, quotation):
        subtotal = Decimal("0")
        total_tax = Decimal("0")
        total_discount = Decimal("0")
        for line in quotation.lines:
            base = line.quantity * line.unit_price
            disc_amt = base * line.discount_percent / 100
            total_discount += disc_amt
            taxable, tax, _gross = cls._line_amounts(
                line.quantity,
                line.unit_price,
                line.discount_percent,
                line.tax_rate,
                bool(quotation.prices_include_vat),
            )
            total_tax += tax
            subtotal += base
        quotation.subtotal = subtotal
        quotation.discount_amount = total_discount
        quotation.tax_amount = total_tax
        quotation.total_amount = subtotal - total_discount + total_tax
        # The quotation may be denominated in a foreign currency. The sale
        # that is later converted from it posts amount_aed in the tenant's
        # base currency, so the FX conversion has to be applied here and not
        # left as the unconverted total.
        rate = quotation.exchange_rate or Decimal("1")
        quotation.amount_aed = (quotation.total_amount * Decimal(str(rate))).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_UP
        )
        db.session.flush()
