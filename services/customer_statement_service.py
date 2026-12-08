"""Customer statement business logic."""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask_babel import gettext
from sqlalchemy import func

from models import ProductReturn, Sale
from models.maintenance import MaintenanceInvoice, MaintenanceOrder, MaintenanceReceipt, MaintenanceReturn
from models.receipt import Receipt


def _scalar_to_decimal(value) -> Decimal:
    """Coerce an aggregate scalar (Decimal/float/int) to Decimal; zero when unavailable."""
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def _to_base_amount(amount, currency, exchange_rate, default_currency) -> Decimal:
    """Convert an amount into the statement's base currency.

    The statement is denominated in one currency, so every document has
    to be converted before it is added to a running balance. A missing or
    unusable rate is treated as one: a document that has no rate of its
    own is already in the base currency.
    """
    value = _scalar_to_decimal(amount)
    source = (currency or default_currency or "").strip().upper()
    if not source or source == (default_currency or "").strip().upper():
        return value
    # Foreign-currency document: a missing/invalid/zero/negative/NaN/inf rate
    # must NOT be silently converted at parity (rate=1). Reject; do not emit a
    # wrong statement balance. Same-currency docs returned above need no rate.
    if exchange_rate is None:
        raise ValueError("Missing exchange rate for foreign-currency statement entry.")
    try:
        rate = Decimal(str(exchange_rate))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid exchange rate for foreign-currency statement entry: {exchange_rate!r}") from exc
    if not rate.is_finite() or rate <= 0:
        raise ValueError(f"Invalid exchange rate for foreign-currency statement entry: {exchange_rate!r}")
    return (value * rate).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


class CustomerStatementService:
    """Build the render context for a customer statement."""

    @classmethod
    def build_statement_context(
        cls,
        *,
        record_id: int,
        date_from: str | None,
        date_to: str | None,
        transaction_type: str,
        default_currency: str,
        tenant_id: int,
        branch_id: int | None,
    ) -> dict:
        """Return ``{"transactions": ..., "final_balance": ..., "filters": ...}``.

        All data access is scoped to ``tenant_id`` and optional ``branch_id``.
        """
        from models import Payment
        from services.payment_service import PaymentService

        sales_query = Sale.query.filter_by(customer_id=record_id, status="confirmed", tenant_id=tenant_id)
        payments_query = Payment.query.filter_by(customer_id=record_id, tenant_id=tenant_id)
        receipts_query = Receipt.query.filter_by(customer_id=record_id, tenant_id=tenant_id)
        returns_query = ProductReturn.query.filter_by(customer_id=record_id, status="approved", tenant_id=tenant_id)

        # The maintenance module has its own receivable, but the customer
        # has one balance: what they owe the company. A maintenance
        # invoice is charged to the customer and a maintenance receipt
        # settles it, so both belong in the statement.
        maintenance_orders_query = MaintenanceOrder.query.filter_by(customer_id=record_id, tenant_id=tenant_id)
        maintenance_invoices_query = (
            MaintenanceInvoice.query.join(MaintenanceOrder, MaintenanceOrder.id == MaintenanceInvoice.order_id)
            .filter(
                MaintenanceOrder.customer_id == record_id,
                MaintenanceOrder.tenant_id == tenant_id,
            )
            .filter(MaintenanceInvoice.posted.is_(True))
            .filter(MaintenanceInvoice.is_archived.is_(False))
        )
        maintenance_receipts_query = MaintenanceReceipt.query.join(
            MaintenanceOrder, MaintenanceOrder.id == MaintenanceReceipt.order_id
        ).filter(
            MaintenanceOrder.customer_id == record_id,
            MaintenanceOrder.tenant_id == tenant_id,
            MaintenanceReceipt.is_archived.is_(False),
        )
        # A maintenance return is a credit note: the customer is owed for the
        # parts put back on the shelf. It reduces the maintenance receivable
        # just like an approved sales return does, so it belongs here.
        maintenance_returns_query = MaintenanceReturn.query.join(
            MaintenanceOrder, MaintenanceOrder.id == MaintenanceReturn.order_id
        ).filter(
            MaintenanceOrder.customer_id == record_id,
            MaintenanceOrder.tenant_id == tenant_id,
            MaintenanceReturn.posted.is_(True),
            MaintenanceReturn.is_archived.is_(False),
        )

        if branch_id is not None:
            sales_query = sales_query.filter(Sale.branch_id == branch_id)
            payments_query = payments_query.filter(Payment.branch_id == branch_id)
            receipts_query = receipts_query.filter(Receipt.branch_id == branch_id)
            returns_query = returns_query.filter(ProductReturn.branch_id == branch_id)
            maintenance_orders_query = maintenance_orders_query.filter(MaintenanceOrder.branch_id == branch_id)
            maintenance_invoices_query = maintenance_invoices_query.filter(MaintenanceOrder.branch_id == branch_id)
            maintenance_receipts_query = maintenance_receipts_query.filter(MaintenanceOrder.branch_id == branch_id)
            maintenance_returns_query = maintenance_returns_query.filter(MaintenanceOrder.branch_id == branch_id)

        if date_from:
            sales_query = sales_query.filter(func.date(Sale.sale_date) >= date_from)
            payments_query = payments_query.filter(func.date(Payment.payment_date) >= date_from)
            receipts_query = receipts_query.filter(func.date(Receipt.receipt_date) >= date_from)
            returns_query = returns_query.filter(func.date(ProductReturn.return_date) >= date_from)
            maintenance_invoices_query = maintenance_invoices_query.filter(
                func.date(MaintenanceInvoice.invoice_date) >= date_from
            )
            maintenance_receipts_query = maintenance_receipts_query.filter(
                func.date(MaintenanceReceipt.receipt_date) >= date_from
            )
            maintenance_returns_query = maintenance_returns_query.filter(
                func.date(MaintenanceReturn.return_date) >= date_from
            )

        opening_balance = Decimal("0")
        if date_from:
            pre_sales_q = Sale.query.filter(
                Sale.customer_id == record_id,
                Sale.status == "confirmed",
                Sale.tenant_id == tenant_id,
                func.date(Sale.sale_date) < date_from,
            )
            pre_payments_q = Payment.query.filter(
                Payment.customer_id == record_id,
                Payment.tenant_id == tenant_id,
                func.date(Payment.payment_date) < date_from,
            )
            pre_receipts_q = Receipt.query.filter(
                Receipt.customer_id == record_id,
                Receipt.tenant_id == tenant_id,
                func.date(Receipt.receipt_date) < date_from,
            )
            pre_returns_q = ProductReturn.query.filter(
                ProductReturn.customer_id == record_id,
                ProductReturn.status == "approved",
                ProductReturn.tenant_id == tenant_id,
                func.date(ProductReturn.return_date) < date_from,
            )
            if branch_id is not None:
                pre_sales_q = pre_sales_q.filter(Sale.branch_id == branch_id)
                pre_payments_q = pre_payments_q.filter(Payment.branch_id == branch_id)
                pre_receipts_q = pre_receipts_q.filter(Receipt.branch_id == branch_id)
                pre_returns_q = pre_returns_q.filter(ProductReturn.branch_id == branch_id)

            pre_sales_total = _scalar_to_decimal(
                pre_sales_q.with_entities(func.coalesce(func.sum(Sale.amount_aed), 0)).scalar()
            )
            pre_payments = pre_payments_q.all()
            pre_payments_net = sum(
                (Decimal(str(p.amount_aed or 0)) if p.direction == "incoming" else -Decimal(str(p.amount_aed or 0)))
                for p in pre_payments
                if p.payment_confirmed or (p.payment_method == "cheque" and not p.rejection_reason)
            )
            # A receipt and its allocated payments share a reference number.
            # Count only the genuinely unallocated remainder in the receipt's
            # own currency: an FX difference is company gain/loss, not
            # customer credit. Rejected/unconfirmed payments never affected
            # the balance, so they cannot suppress a receipt.
            pre_receipts_total = Decimal("0")
            for r in pre_receipts_q.all():
                if not (r.payment_confirmed or (r.payment_method == "cheque" and not r.rejection_reason)):
                    continue
                pre_receipts_total += PaymentService.receipt_unallocated_base(r, pre_payments, tenant_id=tenant_id)
            pre_returns_total = _scalar_to_decimal(
                pre_returns_q.with_entities(func.coalesce(func.sum(ProductReturn.amount_aed), 0)).scalar()
            )
            pre_maintenance_invoices_q = MaintenanceInvoice.query.join(
                MaintenanceOrder, MaintenanceOrder.id == MaintenanceInvoice.order_id
            ).filter(
                MaintenanceOrder.customer_id == record_id,
                MaintenanceOrder.tenant_id == tenant_id,
                MaintenanceInvoice.posted.is_(True),
                MaintenanceInvoice.is_archived.is_(False),
                func.date(MaintenanceInvoice.invoice_date) < date_from,
            )
            pre_maintenance_receipts_q = MaintenanceReceipt.query.join(
                MaintenanceOrder, MaintenanceOrder.id == MaintenanceReceipt.order_id
            ).filter(
                MaintenanceOrder.customer_id == record_id,
                MaintenanceOrder.tenant_id == tenant_id,
                MaintenanceReceipt.is_archived.is_(False),
                func.date(MaintenanceReceipt.receipt_date) < date_from,
            )
            pre_maintenance_returns_q = MaintenanceReturn.query.join(
                MaintenanceOrder, MaintenanceOrder.id == MaintenanceReturn.order_id
            ).filter(
                MaintenanceOrder.customer_id == record_id,
                MaintenanceOrder.tenant_id == tenant_id,
                MaintenanceReturn.posted.is_(True),
                MaintenanceReturn.is_archived.is_(False),
                func.date(MaintenanceReturn.return_date) < date_from,
            )
            if branch_id is not None:
                pre_maintenance_invoices_q = pre_maintenance_invoices_q.filter(MaintenanceOrder.branch_id == branch_id)
                pre_maintenance_receipts_q = pre_maintenance_receipts_q.filter(MaintenanceOrder.branch_id == branch_id)
                pre_maintenance_returns_q = pre_maintenance_returns_q.filter(MaintenanceOrder.branch_id == branch_id)
            pre_maintenance_invoices_total = _scalar_to_decimal(
                pre_maintenance_invoices_q.with_entities(
                    func.coalesce(func.sum(MaintenanceInvoice.amount_aed), 0)
                ).scalar()
            )
            # The receipts carry no base-currency column of their own, so
            # they are converted at their order's rate - the same
            # conversion the statement uses for a sale. A refund receipt is
            # money paid OUT to the customer, so it reduces (not increases)
            # the customer's credit.
            pre_maintenance_receipts_total = Decimal("0")
            for receipt in pre_maintenance_receipts_q.all():
                base = _to_base_amount(
                    receipt.amount,
                    receipt.order.currency if receipt.order else default_currency,
                    receipt.order.exchange_rate if receipt.order else Decimal("1"),
                    default_currency,
                )
                pre_maintenance_receipts_total += -base if receipt.is_refund else base
            pre_maintenance_returns_total = _scalar_to_decimal(
                pre_maintenance_returns_q.with_entities(
                    func.coalesce(func.sum(MaintenanceReturn.total_value_aed), 0)
                ).scalar()
            )
            opening_balance = (
                pre_payments_net
                + pre_receipts_total
                + pre_returns_total
                + pre_maintenance_receipts_total
                + pre_maintenance_returns_total
                - pre_sales_total
                - pre_maintenance_invoices_total
            )

        if date_to:
            sales_query = sales_query.filter(func.date(Sale.sale_date) <= date_to)
            payments_query = payments_query.filter(func.date(Payment.payment_date) <= date_to)
            receipts_query = receipts_query.filter(func.date(Receipt.receipt_date) <= date_to)
            returns_query = returns_query.filter(func.date(ProductReturn.return_date) <= date_to)
            # Maintenance movements are part of the customer's single balance,
            # so the upper bound must apply to them as well - otherwise a
            # statement "up to date_to" still shows later maintenance entries
            # and overstates the closing balance.
            maintenance_invoices_query = maintenance_invoices_query.filter(
                func.date(MaintenanceInvoice.invoice_date) <= date_to
            )
            maintenance_receipts_query = maintenance_receipts_query.filter(
                func.date(MaintenanceReceipt.receipt_date) <= date_to
            )
            maintenance_returns_query = maintenance_returns_query.filter(
                func.date(MaintenanceReturn.return_date) <= date_to
            )

        sales = sales_query.order_by(Sale.sale_date).all()
        payments = payments_query.order_by(Payment.payment_date).all()
        receipts = receipts_query.order_by(Receipt.receipt_date).all()
        returns_list = returns_query.order_by(ProductReturn.return_date).all()

        transactions = []

        for sale in sales:
            sale_lines_data = []
            for idx, line in enumerate(sale.lines, start=1):
                quantity = Decimal(str(line.quantity or 0))
                unit_price = Decimal(str(line.unit_price or 0))
                discount_percent = Decimal(str(line.discount_percent or 0))
                gross_amount = quantity * unit_price
                discount_value = (
                    (gross_amount * discount_percent / Decimal("100")) if discount_percent else Decimal("0")
                )
                sale_lines_data.append(
                    {
                        "index": idx,
                        "product_name": (
                            line.product.get_display_name("ar") if line.product else gettext("بند غير معرف")
                        ),
                        "product_sku": (line.product.sku if line.product and line.product.sku else None),
                        "unit": (line.product.unit if line.product and hasattr(line.product, "unit") else None),
                        "quantity": float(quantity),
                        "unit_price": float(unit_price),
                        "discount_percent": float(discount_percent),
                        "discount_value": float(discount_value),
                        "gross_amount": float(gross_amount),
                        "line_total": float(line.line_total or 0),
                        "notes": line.notes or "",
                    }
                )

            sale_payments = sale.payments.order_by(Payment.payment_date.asc()).all()
            sale_payments_data = []
            last_payment_date = None

            for payment in sale_payments:
                if last_payment_date is None or payment.payment_date > last_payment_date:
                    last_payment_date = payment.payment_date

                cheque = payment.cheque if hasattr(payment, "cheque") else None
                sale_payments_data.append(
                    {
                        "id": payment.id,
                        "payment_number": payment.payment_number,
                        "payment_date": payment.payment_date,
                        "amount_aed": float(payment.amount_aed or 0),
                        "amount_original": float(payment.amount or 0),
                        "currency": payment.currency or default_currency,
                        "exchange_rate": float(payment.exchange_rate or 1),
                        "reference_number": payment.reference_number or "-",
                        "payment_method": payment.payment_method,
                        "payment_method_display": (
                            payment.get_method_display("ar")
                            if hasattr(payment, "get_method_display")
                            else payment.payment_method
                        ),
                        "status_ar": (
                            payment.status_ar
                            if hasattr(payment, "status_ar")
                            else (gettext("مؤكدة ✅") if payment.payment_confirmed else gettext("معلقة ⏳"))
                        ),
                        "payment_confirmed": payment.payment_confirmed,
                        "user": (
                            payment.user.get_display_name("ar")
                            if payment.user and hasattr(payment.user, "get_display_name")
                            else (payment.user.full_name if payment.user else None)
                        ),
                        "notes": payment.notes or "",
                        "direction": payment.direction,
                        "cheque_number": (cheque.cheque_number if cheque else payment.cheque_number),
                        "cheque_bank": cheque.bank_name if cheque else payment.bank_name,
                        "cheque_due_date": cheque.due_date if cheque else None,
                    }
                )

            sale_data = {
                "id": sale.id,
                "number": sale.sale_number,
                "date": sale.sale_date,
                "status": sale.payment_status,
                "subtotal": float(sale.subtotal or 0),
                "discount_amount": float(sale.discount_amount or 0),
                "shipping_cost": float(sale.shipping_cost or 0),
                "tax_rate": float(sale.tax_rate or 0),
                "tax_amount": float(sale.tax_amount or 0),
                "total_amount": float(sale.total_amount or sale.amount_aed or 0),
                "amount_aed": float(sale.amount_aed or 0),
                "paid_amount": float(sale.paid_amount_aed or 0),
                "balance_due": float(sale.balance_due or 0),
                "currency": sale.currency or default_currency,
                "exchange_rate": float(sale.exchange_rate or 1),
                "seller": (
                    sale.seller.get_display_name("ar")
                    if sale.seller and hasattr(sale.seller, "get_display_name")
                    else (sale.seller.full_name if sale.seller else None)
                ),
                "notes": sale.notes or "",
                "lines": sale_lines_data,
                "payments": sale_payments_data,
                "last_payment_date": last_payment_date,
            }

            transactions.append(
                {
                    "date": sale.sale_date,
                    "type": "sale",
                    "reference": sale.sale_number,
                    "debit": float(sale.amount_aed or 0),
                    "credit": 0,
                    "balance": 0,
                    "description": gettext("فاتورة بيع"),
                    "currency": sale.currency or default_currency,
                    "exchange_rate": float(sale.exchange_rate or 1),
                    "paid_amount": float(sale.paid_amount_aed or 0),
                    "balance_due": float(sale.balance_due or 0),
                    "status": sale.payment_status,
                    "sale": sale_data,
                    "_created": getattr(sale, "created_at", None),
                    "_debit_exact": Decimal(str(sale.amount_aed or 0)),
                    "_credit_exact": Decimal("0"),
                }
            )

        for payment in payments:
            payment_amount_dec = Decimal(str(payment.amount_aed or 0))
            is_incoming = payment.direction == "incoming"
            credit_amount = float(payment_amount_dec) if is_incoming else 0.0
            debit_amount = float(payment_amount_dec) if not is_incoming else 0.0

            cheque = payment.cheque if hasattr(payment, "cheque") else None

            transactions.append(
                {
                    "date": payment.payment_date,
                    "type": "payment",
                    "reference": payment.reference_number or payment.payment_number or gettext(f"دفع #{payment.id}"),
                    "debit": debit_amount,
                    "credit": credit_amount,
                    "balance": 0,
                    "description": gettext(
                        "استرداد - {method}" if payment.payment_type == "refund" else "دفعة - {method}"
                    ).format(
                        method=payment.get_method_display("ar")
                        if hasattr(payment, "get_method_display")
                        else payment.payment_method
                    ),
                    "currency": payment.currency or default_currency,
                    "exchange_rate": float(payment.exchange_rate or 1),
                    "paid_amount": credit_amount,
                    "balance_due": 0,
                    "status": (
                        payment.status_ar
                        if hasattr(payment, "status_ar")
                        else (gettext("مؤكدة ✅") if payment.payment_confirmed else gettext("معلقة ⏳"))
                    ),
                    "payment": {
                        "id": payment.id,
                        "payment_number": payment.payment_number,
                        "payment_date": payment.payment_date,
                        "amount_aed": float(payment.amount_aed or 0),
                        "amount_original": float(payment.amount or 0),
                        "base_amount": float(payment.amount_aed or 0),
                        "currency": payment.currency or default_currency,
                        "exchange_rate": float(payment.exchange_rate or 1),
                        "payment_method": payment.payment_method,
                        "payment_method_display": (
                            payment.get_method_display("ar")
                            if hasattr(payment, "get_method_display")
                            else payment.payment_method
                        ),
                        "reference_number": payment.reference_number or "-",
                        "direction": payment.direction,
                        "payment_confirmed": payment.payment_confirmed,
                        "rejection_reason": getattr(payment, "rejection_reason", None),
                        "status_ar": (
                            payment.status_ar
                            if hasattr(payment, "status_ar")
                            else (gettext("مؤكدة ✅") if payment.payment_confirmed else gettext("معلقة ⏳"))
                        ),
                        "user": (
                            payment.user.get_display_name("ar")
                            if payment.user and hasattr(payment.user, "get_display_name")
                            else (payment.user.full_name if payment.user else None)
                        ),
                        "notes": payment.notes or "",
                        "cheque_number": (cheque.cheque_number if cheque else payment.cheque_number),
                        "cheque_bank": cheque.bank_name if cheque else payment.bank_name,
                        "cheque_due_date": (cheque.due_date if cheque else payment.cheque_date),
                        "cheque_clearance_date": cheque.clearance_date if cheque else None,
                    },
                    "_created": getattr(payment, "created_at", None),
                    "_debit_exact": payment_amount_dec if not is_incoming else Decimal("0"),
                    "_credit_exact": payment_amount_dec if is_incoming else Decimal("0"),
                }
            )

        for receipt in receipts:
            receipt_ref = receipt.receipt_number or gettext(f"قبض #{receipt.id}")
            # A receipt larger than the invoices it was allocated to still
            # credits the whole amount in Customer.balance. Show only the
            # genuinely unallocated remainder here: realized FX belongs to
            # the company, so subtracting it here would overstate the
            # customer's credit and break the closing balance.
            unallocated = PaymentService.receipt_unallocated_base(receipt, payments, tenant_id=tenant_id)
            if unallocated <= Decimal("0"):
                continue
            transactions.append(
                {
                    "date": receipt.receipt_date,
                    "type": "receipt",
                    "reference": receipt_ref,
                    "debit": 0,
                    "credit": float(unallocated),
                    "balance": 0,
                    "description": gettext("سند قبض"),
                    "currency": default_currency,
                    "exchange_rate": 1.0,
                    "paid_amount": float(unallocated),
                    "balance_due": 0,
                    "status": gettext("مؤكدة") if receipt.payment_confirmed else gettext("معلقة"),
                    "payment_method": receipt.payment_method,
                    "payment_confirmed": receipt.payment_confirmed,
                    "rejection_reason": getattr(receipt, "rejection_reason", None),
                    "_created": getattr(receipt, "created_at", None),
                    "_debit_exact": Decimal("0"),
                    "_credit_exact": unallocated,
                }
            )

        for ret in returns_list:
            transactions.append(
                {
                    "date": ret.return_date,
                    "type": "return",
                    "reference": ret.return_number,
                    "debit": 0,
                    "credit": float(ret.amount_aed or 0),
                    "balance": 0,
                    "description": gettext("مرتجع مبيعات"),
                    "currency": ret.currency or default_currency,
                    "exchange_rate": float(ret.exchange_rate or 1),
                    "paid_amount": 0,
                    "balance_due": 0,
                    "status": gettext("معتمد"),
                    "_created": getattr(ret, "created_at", None),
                    "_debit_exact": Decimal("0"),
                    "_credit_exact": Decimal(str(ret.amount_aed or 0)),
                }
            )

        for maintenance_invoice in maintenance_invoices_query.all():
            order = maintenance_invoice.order
            transactions.append(
                {
                    "date": maintenance_invoice.invoice_date,
                    "type": "maintenance",
                    "reference": maintenance_invoice.invoice_number,
                    "debit": float(maintenance_invoice.amount_aed or 0),
                    "credit": 0,
                    "balance": 0,
                    "description": gettext("فاتورة صيانة"),
                    "currency": maintenance_invoice.currency or default_currency,
                    "exchange_rate": float(maintenance_invoice.exchange_rate or 1),
                    "paid_amount": float(maintenance_invoice.paid_amount_aed or 0),
                    "balance_due": float(maintenance_invoice.balance_due_aed or 0),
                    "status": gettext("مؤكدة"),
                    "order_number": order.order_number if order else None,
                    "device": (f"{order.device_brand or ''} {order.device_model or ''}".strip() if order else None),
                    "_created": getattr(maintenance_invoice, "created_at", None),
                    "_debit_exact": Decimal(str(maintenance_invoice.amount_aed or 0)),
                    "_credit_exact": Decimal("0"),
                }
            )

        for maintenance_receipt in maintenance_receipts_query.all():
            order = maintenance_receipt.order
            receipt_base = _to_base_amount(
                maintenance_receipt.amount,
                order.currency if order else default_currency,
                order.exchange_rate if order else Decimal("1"),
                default_currency,
            )
            # A refund is money the workshop paid back to the customer. It
            # is the mirror image of a receipt: it must DEBIT the customer's
            # balance (reduce the credit the return created), not credit it
            # a second time.
            is_refund = bool(maintenance_receipt.is_refund)
            transactions.append(
                {
                    "date": maintenance_receipt.receipt_date,
                    "type": "maintenance_receipt",
                    "reference": maintenance_receipt.receipt_number,
                    "debit": float(receipt_base) if is_refund else 0,
                    "credit": 0 if is_refund else float(receipt_base),
                    "balance": 0,
                    "description": gettext("سند استرداد صيانة") if is_refund else gettext("سند قبض صيانة"),
                    "currency": (order.currency if order else default_currency) or default_currency,
                    "exchange_rate": float(order.exchange_rate or 1) if order else 1.0,
                    "paid_amount": 0 if is_refund else float(receipt_base),
                    "balance_due": 0,
                    "status": gettext("مؤكدة"),
                    "payment_method": maintenance_receipt.payment_mode,
                    "payment_confirmed": True,
                    "rejection_reason": None,
                    "order_number": order.order_number if order else None,
                    "_created": getattr(maintenance_receipt, "created_at", None),
                    "_debit_exact": receipt_base if is_refund else Decimal("0"),
                    "_credit_exact": Decimal("0") if is_refund else receipt_base,
                }
            )

        for maintenance_return in maintenance_returns_query.all():
            order = maintenance_return.order
            return_base = _scalar_to_decimal(maintenance_return.total_value_aed)
            transactions.append(
                {
                    "date": maintenance_return.return_date,
                    "type": "maintenance_return",
                    "reference": maintenance_return.return_number,
                    "debit": 0,
                    "credit": float(return_base),
                    "balance": 0,
                    "description": gettext("مرتجع صيانة"),
                    "currency": (order.currency if order else default_currency) or default_currency,
                    "exchange_rate": float(order.exchange_rate or 1) if order else 1.0,
                    "paid_amount": 0,
                    "balance_due": 0,
                    "status": gettext("معتمد"),
                    "order_number": order.order_number if order else None,
                    "_created": getattr(maintenance_return, "created_at", None),
                    "_debit_exact": Decimal("0"),
                    "_credit_exact": return_base,
                }
            )

        def _sort_key(trans):
            # Business date first; then the row's creation time. A voucher
            # stores its chosen date at midnight, so ordering by the raw
            # timestamp put a receipt created in the evening before a sale
            # made in the morning of the same day. The creation time is the
            # actual accounting order within a day.
            d = trans.get("date")
            if isinstance(d, datetime):
                day = (d.replace(tzinfo=None) if d.tzinfo else d).date()
            else:  # pragma: no cover - ORM columns are always DateTime
                day = datetime(d.year, d.month, d.day).date()
            created = trans.get("_created") or trans.get("date")
            if isinstance(created, datetime):
                created = created.replace(tzinfo=None) if created.tzinfo else created
            else:  # pragma: no cover - a transaction always has a date
                created = datetime.combine(day, datetime.min.time())
            return (day, created)

        transactions.sort(key=_sort_key)

        if opening_balance != 0 or date_from:
            transactions.insert(
                0,
                {
                    "date": date_from if date_from else "",
                    "type": "opening",
                    "reference": "",
                    "debit": 0,
                    "credit": 0,
                    "balance": float(opening_balance),
                    "description": gettext("الرصيد الافتتاحي"),
                    "currency": default_currency,
                    "exchange_rate": 1.0,
                    "paid_amount": 0,
                    "balance_due": 0,
                    "status": "",
                    "is_confirmed": True,
                },
            )

        # Compute balances over ALL movements BEFORE applying the display
        # filter. The closing balance is a fact about the customer, not about
        # which movement type is currently selected for display - filtering
        # the rows first used to drop the payments from the running total, so
        # selecting "sales" showed a balance that ignored every receipt.
        running_balance = opening_balance
        all_debit = Decimal("0")
        all_credit = Decimal("0")
        for trans in transactions:
            if trans["type"] == "opening":
                trans["balance"] = float(running_balance)
                continue
            if trans["type"] in ("payment", "receipt"):
                source = trans.get("payment") or trans
                confirmed = bool(source.get("payment_confirmed"))
                pending_cheque = source.get("payment_method") == "cheque" and not source.get("rejection_reason")
                is_confirmed = confirmed or pending_cheque
            else:
                is_confirmed = True
            credit_exact = trans.pop("_credit_exact", Decimal("0"))
            debit_exact = trans.pop("_debit_exact", Decimal("0"))
            if is_confirmed:
                all_debit += debit_exact
                all_credit += credit_exact
                running_balance += credit_exact - debit_exact
            trans["balance"] = float(running_balance)
            trans["is_confirmed"] = is_confirmed

        # Display-only filter, applied AFTER the running balance is complete.
        # The opening row is kept so the reader sees the balance the filtered
        # sequence starts from.
        if transaction_type in {"sale", "payment", "receipt", "return"}:
            transactions = [trans for trans in transactions if trans["type"] in ("opening", transaction_type)]
        elif transaction_type == "maintenance":
            transactions = [
                trans
                for trans in transactions
                if trans["type"] in ("opening", "maintenance", "maintenance_receipt", "maintenance_return")
            ]

        return {
            "transactions": transactions,
            "final_balance": float(running_balance),
            # Totals over ALL confirmed movements (before the display filter)
            # so the printed KPI band still reconciles with the closing balance.
            "all_debit": float(all_debit),
            "all_credit": float(all_credit),
            "filters": {
                "date_from": date_from or "",
                "date_to": date_to or "",
                "transaction_type": transaction_type,
            },
        }
