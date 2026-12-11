import logging
from datetime import datetime
from decimal import Decimal

from flask_babel import gettext

from extensions import db
from services.gl_service import GLService
from utils.error_messages import ErrorMessages
from utils.gl_reference_types import GLRef
from utils.gl_services import (
    gl_ensure_core_accounts,
    gl_get_customer_credit_account,
    gl_get_customer_credit_concept,
    gl_get_default_liquidity_account,
    gl_post_or_fail,
    gl_resolve_exchange_rate,
)

logger = logging.getLogger(__name__)


class ChequeService:
    """Pure business logic for cheque operations. Uses flush only — callers manage transactions."""

    @staticmethod
    def create_cheque(
        cheque_number: str,
        cheque_bank_number: str,
        cheque_type: str,
        bank_name: str,
        bank_branch: str = "",
        account_number: str = "",
        amount=None,
        currency: str | None = None,
        exchange_rate=None,
        issue_date=None,
        due_date=None,
        status: str = "pending",
        drawer_name: str = "",
        drawer_id_number: str = "",
        payee_name: str = "",
        customer_id: int | None = None,
        supplier_id: int | None = None,
        expense_id: int | None = None,
        payment_id: int | None = None,
        notes: str = "",
        user_id: int | None = None,
        branch_id: int | None = None,
        tenant_id: int | None = None,
    ):
        """Create a new cheque. Returns the created cheque (not yet committed)."""
        from models import Cheque
        from services.cheque_service import calculate_amount_aed
        from utils.currency_utils import resolve_tenant_base_currency

        currency = currency or resolve_tenant_base_currency(tenant_id=tenant_id)

        cheque = Cheque(
            cheque_number=cheque_number,
            cheque_bank_number=cheque_bank_number,
            cheque_type=cheque_type,
            bank_name=bank_name,
            bank_branch=bank_branch,
            account_number=account_number,
            amount=amount,
            currency=currency,
            exchange_rate=exchange_rate,
            issue_date=issue_date,
            due_date=due_date,
            drawer_name=drawer_name,
            drawer_id_number=drawer_id_number,
            payee_name=payee_name,
            customer_id=customer_id,
            supplier_id=supplier_id,
            expense_id=expense_id,
            payment_id=payment_id,
            notes=notes,
            user_id=user_id,
            branch_id=branch_id,
            tenant_id=tenant_id,
            status=status,
        )
        calculate_amount_aed(cheque)
        cheque.update_status_based_on_date()
        db.session.add(cheque)
        return cheque

    # ── read-side scoped lookups extracted from routes/cheques.py ──

    @staticmethod
    def scoped_cheques_query(tenant_id=None, branch_id=None):
        """Active-cheque query filtered by tenant and branch scope."""
        from models import Cheque

        query = Cheque.query.filter_by(is_active=True)
        if tenant_id is not None:
            query = query.filter(Cheque.tenant_id == tenant_id)
        if branch_id is not None:
            query = query.filter(Cheque.branch_id == branch_id)
        return query

    @staticmethod
    def scoped_customers_query(tenant_id=None, branch_id=None):
        """Active-customer query visible from the branch (sales/payments/receipts union)."""
        from sqlalchemy import select

        from models import Customer, Payment, Sale
        from models.receipt import Receipt

        query = Customer.query.filter(Customer.is_active)
        if tenant_id is not None:
            query = query.filter(Customer.tenant_id == tenant_id)
        if branch_id is None:
            return query

        sale_ids = select(Sale.customer_id).where(
            Sale.customer_id.isnot(None),
            Sale.branch_id == branch_id,
        )
        payment_ids = select(Payment.customer_id).where(
            Payment.customer_id.isnot(None),
            Payment.branch_id == branch_id,
        )
        receipt_ids = select(Receipt.customer_id).where(
            Receipt.customer_id.isnot(None),
            Receipt.branch_id == branch_id,
        )
        return query.filter(Customer.id.in_(sale_ids.union(payment_ids, receipt_ids)))

    @staticmethod
    def scoped_suppliers_query(tenant_id=None, branch_id=None):
        """Active-supplier query visible from the branch (purchases/payments union)."""
        from sqlalchemy import select

        from models import Payment, Purchase, Supplier

        query = Supplier.query.filter(Supplier.is_active)
        if tenant_id is not None:
            query = query.filter(Supplier.tenant_id == tenant_id)
        if branch_id is None:
            return query

        purchase_ids = select(Purchase.supplier_id).where(
            Purchase.supplier_id.isnot(None),
            Purchase.branch_id == branch_id,
        )
        payment_ids = select(Payment.supplier_id).where(
            Payment.supplier_id.isnot(None),
            Payment.branch_id == branch_id,
        )
        return query.filter(Supplier.id.in_(purchase_ids.union(payment_ids)))

    @staticmethod
    def has_gl_references(cheque, ref_types):
        """True when any GL journal entry references this cheque."""
        from models import GLJournalEntry

        return (
            GLJournalEntry.query.filter(
                GLJournalEntry.reference_type.in_(ref_types),
                GLJournalEntry.reference_id == cheque.id,
                GLJournalEntry.tenant_id == cheque.tenant_id,
            ).first()
            is not None
        )


def validate_cheque(cheque):
    # BusinessRuleError, not ValueError: these are field validations, and the
    # route layer must show the field name rather than treat them as a crash.
    # It still subclasses ValueError, so any existing `except ValueError` keeps
    # working.
    from utils.error_messages import BusinessRuleError, ErrorCategory

    if not cheque.cheque_number:
        raise BusinessRuleError(
            gettext("رقم الشيك مطلوب. أدخل رقم الشيك ثم أعد المحاولة."),
            category=ErrorCategory.VALIDATION,
            field="cheque_number",
        )
    if not cheque.cheque_bank_number:
        raise BusinessRuleError(
            gettext("رقم الشيك البنكي مطلوب. أدخل الرقم كما هو مدوّن على الشيك ثم أعد المحاولة."),
            category=ErrorCategory.VALIDATION,
            field="cheque_bank_number",
        )
    if not cheque.bank_name:
        raise BusinessRuleError(
            gettext("اسم البنك مطلوب. اختر البنك من القائمة أو اكتب اسمه ثم أعد المحاولة."),
            category=ErrorCategory.VALIDATION,
            field="bank_name",
        )
    if not cheque.amount or cheque.amount <= 0:
        raise BusinessRuleError(
            gettext("المبلغ يجب أن يكون أكبر من صفر. أدخل المبلغ الفعلي للشيك."),
            category=ErrorCategory.VALIDATION,
            field="amount",
        )
    if not cheque.issue_date:
        raise BusinessRuleError(
            gettext("تاريخ الإصدار مطلوب. اختر تاريخ الإصدار من التقويم."),
            category=ErrorCategory.VALIDATION,
            field="issue_date",
        )
    if not cheque.due_date:
        raise BusinessRuleError(
            gettext("تاريخ الاستحقاق مطلوب. اختر تاريخ الاستحقاق من التقويم."),
            category=ErrorCategory.VALIDATION,
            field="due_date",
        )
    if cheque.cheque_type not in ("incoming", "outgoing"):
        raise BusinessRuleError(
            gettext('نوع الشيك غير صحيح. اختر "وارد" أو "صادر" فقط.'),
            category=ErrorCategory.VALIDATION,
            field="cheque_type",
        )


def calculate_amount_aed(cheque):
    from utils.currency_utils import convert_and_quantize_aed, resolve_tenant_base_currency

    tenant_id = cheque.tenant_id if cheque is not None else None
    base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
    cheque.amount_aed = convert_and_quantize_aed(
        cheque.amount,
        cheque.currency,
        cheque.exchange_rate,
        base_currency=base_currency,
        tenant_id=tenant_id,
    )


def _post_gl(cheque, lines, description, reference_type):
    from utils.currency_utils import resolve_tenant_base_currency

    tenant_id = cheque.tenant_id if cheque is not None else None
    base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
    gl_ensure_core_accounts(tenant_id=tenant_id)
    return gl_post_or_fail(
        lines=lines,
        description=description,
        reference_type=reference_type,
        reference_id=cheque.id,
        currency=base_currency,
        exchange_rate=1.0,
        branch_id=cheque.branch_id,
        tenant_id=tenant_id,
    )


def _existing_posted_entry(cheque, reference_type):
    """حارس عدم التكرار — القيد المرحّل لا يُرحَّل مرة أخرى أبداً."""
    from models import GLJournalEntry
    from utils.gl_reference_types import ref_variants

    q = GLJournalEntry.query.filter(
        GLJournalEntry.reference_type.in_(ref_variants(reference_type)),
        GLJournalEntry.reference_id == cheque.id,
        GLJournalEntry.status == "posted",
    )
    tid = cheque.tenant_id if cheque is not None else None
    if tid is not None:
        q = q.filter(GLJournalEntry.tenant_id == tid)
    return q.order_by(GLJournalEntry.id.desc()).first()


def _linked_payment_receipts(cheque):
    """Payments and receipts carrying this cheque, both tenant-scoped."""
    from models.payment import Payment
    from models.receipt import Receipt

    tid = cheque.tenant_id if cheque is not None else None
    pmt_q = Payment.query.filter_by(cheque_id=cheque.id)
    rcpt_q = Receipt.query.filter_by(cheque_id=cheque.id)
    if tid:
        pmt_q = pmt_q.filter(Payment.tenant_id == tid)
        rcpt_q = rcpt_q.filter(Receipt.tenant_id == tid)
    return pmt_q.all(), rcpt_q.all()


def _standalone_subledger_applied(cheque):
    """A bare /cheques/create cheque moved the cached balance at receive/issue.

    There is no linked Payment/Receipt to testify to that, so the persisted
    CHEQUE_RECEIVE / CHEQUE_ISSUE GL entry is the fact we reverse against.
    """
    if _existing_posted_entry(cheque, GLRef.CHEQUE_RECEIVE) is not None:
        return True
    return _existing_posted_entry(cheque, GLRef.CHEQUE_ISSUE) is not None


def process_cheque_deposit(cheque, deposit_date=None):
    from utils.error_messages import BusinessRuleError, ErrorCategory

    if cheque.status not in ["pending", "under_collection"]:
        raise BusinessRuleError(
            ErrorMessages.cheque_wrong_state("إيداع", cheque.status_ar, "قيد التحصيل أو معلق"),
            category=ErrorCategory.STATE,
        )
    cheque.status = "deposited"
    cheque.deposit_date = deposit_date or datetime.now().date()


def process_cheque_receive(cheque):
    if cheque.cheque_type != "incoming":
        return None
    existing = _existing_posted_entry(cheque, GLRef.CHEQUE_RECEIVE)
    if existing is not None:
        return existing
    credit_account = (
        gl_get_customer_credit_account(
            cheque.customer,
            branch_id=cheque.branch_id,
            tenant_id=(cheque.tenant_id if cheque is not None else None),
        )
        if cheque.customer_id
        else GLService.get_account_code_for_concept(
            "AR",
            branch_id=cheque.branch_id,
            tenant_id=(cheque.tenant_id if cheque is not None else None),
        )
    )
    credit_concept = gl_get_customer_credit_concept(cheque.customer) if cheque.customer_id else "AR"
    lines = [
        {
            "account": GLService.get_account_code_for_concept(
                "CHEQUES_UNDER_COLLECTION",
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            ),
            "concept_code": "CHEQUES_UNDER_COLLECTION",
            "debit": cheque.amount_aed,
            "credit": 0,
            "description": gettext(f"استلام شيك رقم {cheque.cheque_bank_number}"),
        },
        {
            "account": credit_account,
            "concept_code": credit_concept,
            "debit": 0,
            "credit": cheque.amount_aed,
            "description": gettext(f"استلام شيك من عميل - رقم {cheque.cheque_bank_number}"),
        },
    ]
    entry = _post_gl(
        cheque,
        lines,
        description=gettext(f"استلام شيك وارد رقم {cheque.cheque_bank_number}"),
        reference_type=GLRef.CHEQUE_RECEIVE,
    )
    # A standalone cheque from /cheques/create has no linked Receipt, so the
    # voucher path never credited the customer's cached balance. Credit it
    # here; bounce/cancel reverse it against this persisted GL entry.
    payments, receipts = _linked_payment_receipts(cheque)
    if not payments and not receipts and cheque.customer_id:
        cheque.customer.apply_receipt(cheque.amount_aed or Decimal("0"))
    return entry


def process_cheque_issue(cheque):
    if cheque.cheque_type != "outgoing":
        return None

    # الشيكات المرتبطة بالمصروفات: قيد المصروف سجّل Cr. Deferred Cheques Payable مباشرة
    if cheque.expense_id:
        return None

    existing = _existing_posted_entry(cheque, GLRef.CHEQUE_ISSUE)
    if existing is not None:
        return existing

    if cheque.supplier_id:
        debit_account = GLService.get_account_code_for_concept(
            "AP",
            branch_id=cheque.branch_id,
            tenant_id=(cheque.tenant_id if cheque is not None else None),
        )
        debit_concept = "AP"
    elif cheque.customer_id:
        debit_account = gl_get_customer_credit_account(
            cheque.customer,
            branch_id=cheque.branch_id,
            tenant_id=(cheque.tenant_id if cheque is not None else None),
        )
        debit_concept = gl_get_customer_credit_concept(cheque.customer)
    else:
        debit_account = GLService.get_account_code_for_concept(
            "AP",
            branch_id=cheque.branch_id,
            tenant_id=(cheque.tenant_id if cheque is not None else None),
        )
        debit_concept = "AP"
    lines = [
        {
            "account": debit_account,
            "concept_code": debit_concept,
            "debit": cheque.amount_aed,
            "credit": 0,
            "description": gettext(f"إصدار شيك رقم {cheque.cheque_bank_number}"),
        },
        {
            "account": GLService.get_account_code_for_concept(
                "DEFERRED_CHEQUES_PAYABLE",
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            ),
            "concept_code": "DEFERRED_CHEQUES_PAYABLE",
            "debit": 0,
            "credit": cheque.amount_aed,
            "description": gettext(f"إصدار شيك - رقم {cheque.cheque_bank_number}"),
        },
    ]
    entry = _post_gl(
        cheque,
        lines,
        description=gettext(f"إصدار شيك صادر رقم {cheque.cheque_bank_number}"),
        reference_type=GLRef.CHEQUE_ISSUE,
    )
    cheque.gl_journal_entry_id = entry.id
    # A standalone cheque has no linked Payment/Receipt to carry the AP/AR
    # effect. Apply it here and let bounce/cancel reverse it once, using the
    # persisted CHEQUE_ISSUE entry as the proof it was applied.
    payments, receipts = _linked_payment_receipts(cheque)
    if not payments and not receipts and not cheque.expense_id:
        if cheque.supplier_id:
            from models.supplier import Supplier

            tid = cheque.tenant_id if cheque is not None else None
            supplier_q = Supplier.query.filter_by(id=cheque.supplier_id)
            if tid:
                supplier_q = supplier_q.filter(Supplier.tenant_id == tid)
            supplier = supplier_q.first()
            if supplier:
                supplier.apply_payment(cheque.amount_aed or Decimal("0"))
        elif cheque.customer_id and cheque.customer:
            cheque.customer.adjust_balance(-(cheque.amount_aed or Decimal("0")))
    return entry


def _create_clearing_journal_entry(cheque):
    bank_account = gl_get_default_liquidity_account(
        "bank",
        branch_id=cheque.branch_id,
        tenant_id=(cheque.tenant_id if cheque is not None else None),
    )
    lines = []
    if cheque.cheque_type == "incoming":
        lines.append(
            {
                "account": bank_account,
                "explicit_account_allowed": True,
                "debit": cheque.actual_amount_aed,
                "credit": 0,
                "description": gettext(f"صرف شيك وارد رقم {cheque.cheque_bank_number}"),
            }
        )
        lines.append(
            {
                "account": GLService.get_account_code_for_concept(
                    "CHEQUES_UNDER_COLLECTION",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                ),
                "concept_code": "CHEQUES_UNDER_COLLECTION",
                "debit": 0,
                "credit": cheque.amount_aed,
                "description": gettext(f"صرف شيك رقم {cheque.cheque_bank_number}"),
            }
        )
        if cheque.currency_gain_loss and abs(cheque.currency_gain_loss) > Decimal("0.01"):
            if cheque.currency_gain_loss > 0:
                lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "FX_GAIN",
                            branch_id=cheque.branch_id,
                            tenant_id=(cheque.tenant_id if cheque is not None else None),
                        ),
                        "concept_code": "FX_GAIN",
                        "debit": 0,
                        "credit": abs(cheque.currency_gain_loss),
                        "description": gettext(f"ربح فرق عملة - شيك {cheque.cheque_bank_number}"),
                    }
                )
            else:
                lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "FX_LOSS",
                            branch_id=cheque.branch_id,
                            tenant_id=(cheque.tenant_id if cheque is not None else None),
                        ),
                        "concept_code": "FX_LOSS",
                        "debit": abs(cheque.currency_gain_loss),
                        "credit": 0,
                        "description": gettext(f"خسارة فرق عملة - شيك {cheque.cheque_bank_number}"),
                    }
                )
    elif cheque.cheque_type == "outgoing":
        lines.append(
            {
                "account": GLService.get_account_code_for_concept(
                    "DEFERRED_CHEQUES_PAYABLE",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                ),
                "concept_code": "DEFERRED_CHEQUES_PAYABLE",
                "debit": cheque.amount_aed,
                "credit": 0,
                "description": gettext(f"صرف شيك صادر رقم {cheque.cheque_bank_number}"),
            }
        )
        lines.append(
            {
                "account": bank_account,
                "explicit_account_allowed": True,
                "debit": 0,
                "credit": cheque.actual_amount_aed,
                "description": gettext(f"صرف شيك رقم {cheque.cheque_bank_number}"),
            }
        )
        if cheque.currency_gain_loss and abs(cheque.currency_gain_loss) > Decimal("0.01"):
            if cheque.currency_gain_loss > 0:
                lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "FX_LOSS",
                            branch_id=cheque.branch_id,
                            tenant_id=(cheque.tenant_id if cheque is not None else None),
                        ),
                        "concept_code": "FX_LOSS",
                        "debit": abs(cheque.currency_gain_loss),
                        "credit": 0,
                        "description": gettext(f"خسارة فرق عملة - شيك {cheque.cheque_bank_number}"),
                    }
                )
            else:
                lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "FX_GAIN",
                            branch_id=cheque.branch_id,
                            tenant_id=(cheque.tenant_id if cheque is not None else None),
                        ),
                        "concept_code": "FX_GAIN",
                        "debit": 0,
                        "credit": abs(cheque.currency_gain_loss),
                        "description": gettext(f"ربح فرق عملة - شيك {cheque.cheque_bank_number}"),
                    }
                )
    if lines:
        _post_gl(
            cheque,
            lines=lines,
            description=gettext(f"صرف شيك {cheque.cheque_type_ar} رقم {cheque.cheque_bank_number}"),
            reference_type=GLRef.CHEQUE_CLEAR,
        )


def process_cheque_clear(cheque, clearance_date=None, clearance_exchange_rate=None):
    from utils.error_messages import BusinessRuleError, ErrorCategory

    if cheque.status not in ["deposited", "pending"]:
        raise BusinessRuleError(
            ErrorMessages.cheque_wrong_state("تأكيد صرف", cheque.status_ar, "مُودع في البنك"),
            category=ErrorCategory.STATE,
        )
    try:
        from utils.currency_utils import resolve_tenant_base_currency

        tenant_id_for_base = cheque.tenant_id if cheque is not None else None
        base_currency = resolve_tenant_base_currency(tenant_id=tenant_id_for_base)
        cheque.status = "cleared"
        cheque.clearance_date = clearance_date or datetime.now().date()
        same_currency = (cheque.currency or "").upper() == (base_currency or "").upper()
        rate_supplied = clearance_exchange_rate is not None and str(clearance_exchange_rate).strip() != ""
        if not same_currency and rate_supplied:
            try:
                _rate = Decimal(str(clearance_exchange_rate))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Invalid clearance exchange rate: {clearance_exchange_rate!r}") from exc
            if not _rate.is_finite() or _rate <= Decimal("0"):
                raise ValueError(f"Invalid clearance exchange rate: {clearance_exchange_rate!r}")
            cheque.clearance_exchange_rate = _rate
        elif not same_currency:
            try:
                rate_info = gl_resolve_exchange_rate(
                    cheque.clearance_date,
                    cheque.currency,
                    base_currency,
                    (cheque.tenant_id if cheque is not None else None),
                )
            except Exception:
                # A clearance rate that cannot be resolved must not fall back
                # to the issue rate: that silently books realized FX as 0.
                logger.exception("Clearance rate resolution failed", exc_info=True)
                raise
            if not rate_info.get("ok") or not rate_info.get("rate"):
                raise ValueError(f"No clearance exchange rate available for {cheque.currency}->{base_currency}")
            cheque.clearance_exchange_rate = Decimal(str(rate_info["rate"]))
            if not cheque.clearance_exchange_rate.is_finite() or cheque.clearance_exchange_rate <= 0:
                raise ValueError(f"Invalid clearance exchange rate: {rate_info.get('rate')!r}")
        else:
            cheque.clearance_exchange_rate = Decimal("1.0")
        from utils.currency_utils import convert_and_quantize_aed as _cq

        cheque.actual_amount_aed = _cq(
            cheque.amount,
            cheque.currency,
            cheque.clearance_exchange_rate,
            base_currency=base_currency,
            tenant_id=(cheque.tenant_id if cheque is not None else None),
        )
        cheque.currency_gain_loss = cheque.actual_amount_aed - cheque.amount_aed
        _create_clearing_journal_entry(cheque)
        tid = cheque.tenant_id if cheque is not None else None

        # One cheque can settle several vouchers: confirm every linked record,
        # not just the first the query happened to return.
        payments, receipts = _linked_payment_receipts(cheque)
        from services.payment_service import PaymentService

        for payment in payments:
            payment.confirm_payment()
            # Cheque-backed payments are unconfirmed at creation, so the
            # supplier FX hook skipped them. Settle that leg now at the
            # quantized base amount; the unwind stays gated on full settlement.
            PaymentService.settle_cheque_payment_fx(payment, tid)
        for receipt in receipts:
            receipt.confirm_receipt()
    except Exception:
        logger.exception(f"Fatal error processing clear for cheque {cheque.id}")
        raise


def _create_bounce_journal_entry(cheque):
    lines = []
    if cheque.cheque_type == "incoming":
        ar_account = (
            gl_get_customer_credit_account(
                cheque.customer,
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
            if cheque.customer_id
            else GLService.get_account_code_for_concept(
                "AR",
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
        )
        ar_concept = gl_get_customer_credit_concept(cheque.customer) if cheque.customer_id else "AR"
        lines.append(
            {
                "account": ar_account,
                "concept_code": ar_concept,
                "debit": cheque.amount_aed,
                "credit": 0,
                "description": gettext(f"ارتداد شيك رقم {cheque.cheque_bank_number} - إرجاع الدين"),
            }
        )
        lines.append(
            {
                "account": GLService.get_account_code_for_concept(
                    "CHEQUES_UNDER_COLLECTION",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                ),
                "concept_code": "CHEQUES_UNDER_COLLECTION",
                "debit": 0,
                "credit": cheque.amount_aed,
                "description": gettext(f"ارتداد شيك رقم {cheque.cheque_bank_number}"),
            }
        )
    elif cheque.cheque_type == "outgoing":
        lines.append(
            {
                "account": GLService.get_account_code_for_concept(
                    "DEFERRED_CHEQUES_PAYABLE",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                ),
                "concept_code": "DEFERRED_CHEQUES_PAYABLE",
                "debit": cheque.amount_aed,
                "credit": 0,
                "description": gettext(f"ارتداد شيك صادر رقم {cheque.cheque_bank_number}"),
            }
        )
        if cheque.expense_id:
            from models.expense import Expense

            expense = db.session.get(Expense, cheque.expense_id)
            category_account = (
                expense.category.gl_account_code
                if expense and expense.category and expense.category.gl_account_code
                else None
            )
            if category_account:
                # An explicit category account must not be overridden by a
                # concept mapping (the cancel path already does this).
                credit_account = category_account
                credit_concept = None
            else:
                credit_account = GLService.get_account_code_for_concept(
                    "MISC_EXPENSE",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                )
                credit_concept = "MISC_EXPENSE"
        elif cheque.supplier_id:
            credit_account = GLService.get_account_code_for_concept(
                "AP",
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
            credit_concept = "AP"
        elif cheque.customer_id:
            credit_account = gl_get_customer_credit_account(
                cheque.customer,
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
            credit_concept = gl_get_customer_credit_concept(cheque.customer)
        else:
            credit_account = GLService.get_account_code_for_concept(
                "AP",
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
            credit_concept = "AP"
        lines.append(
            {
                "account": credit_account,
                "concept_code": credit_concept,
                "debit": 0,
                "credit": cheque.amount_aed,
                "description": gettext(f"ارتداد شيك رقم {cheque.cheque_bank_number} - إرجاع الالتزام"),
            }
        )
    if lines:
        _post_gl(
            cheque,
            lines=lines,
            description=gettext(f"ارتداد شيك {cheque.cheque_type_ar} رقم {cheque.cheque_bank_number}"),
            reference_type=GLRef.CHEQUE_BOUNCE,
        )


def process_cheque_bounce(cheque, reason, bounce_fee=None):
    from utils.error_messages import BusinessRuleError, ErrorCategory

    # Enforce proper lifecycle: bounce should only happen after deposit
    # (incoming) or from pending/outgoing. Prevent direct pending→bounce for incoming.
    if cheque.cheque_type == "incoming" and cheque.status == "pending":
        raise BusinessRuleError(
            ErrorMessages.cheque_bounce_requires_deposit(),
            category=ErrorCategory.STATE,
        )
    if cheque.status not in ["deposited", "pending"]:
        raise BusinessRuleError(
            ErrorMessages.cheque_wrong_state("رفض", cheque.status_ar, "مُودع في البنك أو معلق"),
            category=ErrorCategory.STATE,
        )
    try:
        cheque.status = "bounced"
        cheque.bounce_reason = reason
        cheque.clearance_date = datetime.now().date()
        _create_bounce_journal_entry(cheque)
        if bounce_fee is not None and bounce_fee > 0:
            from models import GLJournalEntry
            from services.gl_posting import post_or_fail

            fee_desc = gettext(f"رسوم ارتداد شيك {cheque.cheque_type_ar} رقم {cheque.cheque_bank_number}")
            # Idempotency guard: reuse the canonical existence checker (no
            # description match) so a repeated bounce never double-posts.
            from utils.gl_reference_types import ref_variants

            # The main bounce entry already uses CHEQUE_BOUNCE for this cheque,
            # so guarding the fee on that reference suppressed it every time.
            existing_fee_q = GLJournalEntry.query.filter(
                GLJournalEntry.reference_type.in_(ref_variants(GLRef.CHEQUE_BOUNCE_FEE)),
                GLJournalEntry.reference_id == cheque.id,
                GLJournalEntry.status == "posted",
            )
            if cheque.tenant_id is not None:
                existing_fee_q = existing_fee_q.filter(GLJournalEntry.tenant_id == cheque.tenant_id)
            if existing_fee_q.first() is None:
                expense_account = GLService.get_account_code_for_concept(
                    "MISC_EXPENSE",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                )
                bank_account = gl_get_default_liquidity_account(
                    "bank",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                )
                fee_lines = [
                    {
                        "account": expense_account,
                        "concept_code": "MISC_EXPENSE",
                        "debit": Decimal(str(bounce_fee)),
                        "credit": 0,
                        "description": gettext(f"رسوم ارتداد شيك رقم {cheque.cheque_bank_number}"),
                    },
                    {
                        "account": bank_account,
                        "concept_code": "BANK",
                        "debit": 0,
                        "credit": Decimal(str(bounce_fee)),
                        "description": gettext(f"خصم رسوم ارتداد شيك رقم {cheque.cheque_bank_number}"),
                    },
                ]
                post_or_fail(
                    fee_lines,
                    description=fee_desc,
                    reference_type=GLRef.CHEQUE_BOUNCE_FEE,
                    reference_id=cheque.id,
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                )
        tid = cheque.tenant_id if cheque is not None else None
        payments, receipts = _linked_payment_receipts(cheque)
        # A standalone cheque from /cheques/create credits/debits the cached
        # balance at receive/issue; its persisted GL entry is the proof. A
        # cheque that never posted GL moved nothing and must not be reversed.
        subledger_applied = bool(payments or receipts) or _standalone_subledger_applied(cheque)
        if subledger_applied and cheque.cheque_type == "incoming" and cheque.customer_id and cheque.customer:
            cheque.customer.adjust_balance(-(cheque.amount_aed or Decimal("0")))
        # An outgoing customer refund cheque debited AR at issue; the bounce
        # restores AR in the GL, so the customer's cached balance must rise by
        # the same amount — symmetric with create_customer_refund.
        if (
            subledger_applied
            and cheque.cheque_type == "outgoing"
            and cheque.customer_id
            and cheque.customer
            and not cheque.expense_id
        ):
            cheque.customer.adjust_balance(cheque.amount_aed or Decimal("0"))
        for payment in payments:
            payment.reject_payment(reason)
        if subledger_applied and cheque.cheque_type == "outgoing" and cheque.supplier_id and not cheque.expense_id:
            from models.supplier import Supplier

            supplier_q = Supplier.query.filter_by(id=cheque.supplier_id)
            if tid:
                supplier_q = supplier_q.filter(Supplier.tenant_id == tid)
            supplier = supplier_q.first()
            if supplier:
                supplier.apply_payment(-Decimal(str(cheque.amount_aed or 0)))
        for receipt in receipts:
            receipt.reject_receipt(reason)
    except Exception:
        logger.exception(f"Fatal error processing bounce for cheque {cheque.id}")
        raise


def _create_cancel_journal_entry(cheque):
    lines = []
    if cheque.cheque_type == "incoming":
        ar_account = (
            gl_get_customer_credit_account(
                cheque.customer,
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
            if cheque.customer_id
            else GLService.get_account_code_for_concept(
                "AR",
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
        )
        ar_concept = gl_get_customer_credit_concept(cheque.customer) if cheque.customer_id else "AR"
        lines = [
            {
                "account": ar_account,
                "concept_code": ar_concept,
                "debit": cheque.amount_aed,
                "credit": 0,
                "description": gettext(f"إلغاء شيك وارد رقم {cheque.cheque_bank_number}"),
            },
            {
                "account": GLService.get_account_code_for_concept(
                    "CHEQUES_UNDER_COLLECTION",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                ),
                "concept_code": "CHEQUES_UNDER_COLLECTION",
                "debit": 0,
                "credit": cheque.amount_aed,
                "description": gettext(f"إلغاء شيك رقم {cheque.cheque_bank_number}"),
            },
        ]
    elif cheque.cheque_type == "outgoing":
        if cheque.expense_id:
            from models.expense import Expense

            expense = db.session.get(Expense, cheque.expense_id)
            if expense and expense.category and expense.category.gl_account_code:
                credit_account = expense.category.gl_account_code
                credit_concept = None
            else:
                credit_account = GLService.get_account_code_for_concept(
                    "MISC_EXPENSE",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                )
                credit_concept = "MISC_EXPENSE"
        elif cheque.supplier_id:
            credit_account = GLService.get_account_code_for_concept(
                "AP",
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
            credit_concept = "AP"
        elif cheque.customer_id:
            credit_account = gl_get_customer_credit_account(
                cheque.customer,
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
            credit_concept = gl_get_customer_credit_concept(cheque.customer)
        else:
            credit_account = GLService.get_account_code_for_concept(
                "AP",
                branch_id=cheque.branch_id,
                tenant_id=(cheque.tenant_id if cheque is not None else None),
            )
            credit_concept = "AP"
        lines = [
            {
                "account": GLService.get_account_code_for_concept(
                    "DEFERRED_CHEQUES_PAYABLE",
                    branch_id=cheque.branch_id,
                    tenant_id=(cheque.tenant_id if cheque is not None else None),
                ),
                "concept_code": "DEFERRED_CHEQUES_PAYABLE",
                "debit": cheque.amount_aed,
                "credit": 0,
                "description": gettext(f"إلغاء شيك صادر رقم {cheque.cheque_bank_number}"),
            },
            {
                "account": credit_account,
                "concept_code": credit_concept,
                "debit": 0,
                "credit": cheque.amount_aed,
                "description": gettext(f"إلغاء شيك رقم {cheque.cheque_bank_number}"),
            },
        ]
    if lines:
        _post_gl(
            cheque,
            lines=lines,
            description=gettext(f"إلغاء شيك {cheque.cheque_type_ar} رقم {cheque.cheque_bank_number}"),
            reference_type=GLRef.CHEQUE_CANCEL,
        )


def process_cheque_cancel(cheque, reason=None, *, create_gl=True):
    from utils.error_messages import BusinessRuleError, ErrorCategory

    if cheque.status == "cancelled":
        return
    if cheque.status == "cleared":
        raise BusinessRuleError(
            gettext(
                "لا يمكن إلغاء شيك تم صرفه وتحصيله من البنك. "
                "الرصيد مُقيَّد بالفعل في الحسابات، والإلغاء سيُبطل قيدًا مُرحَّلًا. "
                "استخدم قيداً عكسياً محاسبياً لتصحيحه."
            ),
            category=ErrorCategory.STATE,
        )
    # A bounced cheque is already fully reversed by the bounce entry —
    # cancelling it must not post the same reversal a second time.
    skip_gl = cheque.status == "bounced"
    cheque.status = "cancelled"
    if reason:
        cheque.notes = (cheque.notes or "") + f"\nسبب الإلغاء: {reason}"
    if create_gl and not skip_gl:
        _create_cancel_journal_entry(cheque)

    tid = cheque.tenant_id if cheque is not None else None
    payments, receipts = _linked_payment_receipts(cheque)
    # Linked records or a persisted receive/issue GL entry prove the cached
    # balances were touched. A cheque that never posted GL moved nothing.
    subledger_applied = bool(payments or receipts) or _standalone_subledger_applied(cheque)
    for payment in payments:
        payment.reject_payment(reason or gettext("تم إلغاء الشيك"))
    for receipt in receipts:
        receipt.reject_receipt(reason or gettext("تم إلغاء الشيك"))

    # Cancelling an incoming cheque restores the customer's receivable in the
    # GL and drops the payment from the statement, so the cached balance must
    # lose the credit it gained when the cheque was received. A bounced cheque
    # was already reversed by process_cheque_bounce - never reverse it twice.
    if (
        create_gl
        and not skip_gl
        and subledger_applied
        and cheque.cheque_type == "incoming"
        and cheque.customer_id
        and cheque.customer
    ):
        cheque.customer.adjust_balance(-(cheque.amount_aed or Decimal("0")))

    # Cancelling an outgoing customer-refund cheque restores the customer's AR
    # in the GL, so the cached balance must lose the debit it took at issue.
    # A bounced cheque was already reversed by process_cheque_bounce.
    if (
        create_gl
        and not skip_gl
        and subledger_applied
        and cheque.cheque_type == "outgoing"
        and cheque.customer_id
        and cheque.customer
        and not cheque.expense_id
    ):
        cheque.customer.adjust_balance(cheque.amount_aed or Decimal("0"))

    # Cancelling an outgoing supplier cheque restores AP in the GL, so restore
    # the cached supplier paid total to keep the balance consistent. A bounced
    # cheque already restored it - skip_gl guards this sub-ledger leg too.
    if (
        create_gl
        and not skip_gl
        and subledger_applied
        and cheque.cheque_type == "outgoing"
        and cheque.supplier_id
        and not cheque.expense_id
    ):
        from models.supplier import Supplier

        tid = cheque.tenant_id if cheque is not None else None
        supplier_q = Supplier.query.filter_by(id=cheque.supplier_id)
        if tid:
            supplier_q = supplier_q.filter(Supplier.tenant_id == tid)
        supplier = supplier_q.first()
        if supplier:
            supplier.apply_payment(-Decimal(str(cheque.amount_aed or 0)))


def register_cheque_event_listeners():
    from datetime import date

    from sqlalchemy import event

    from models import Cheque

    @event.listens_for(Cheque, "before_insert")
    @event.listens_for(Cheque, "before_update")
    def _auto_update_status(mapper, connection, target):
        try:
            if target.status == "pending" and target.due_date:
                due = target.due_date.date() if isinstance(target.due_date, datetime) else target.due_date
                today = date.today()
                days_overdue = (today - due).days
                if days_overdue > 7:
                    logger.warning(f"Cheque {target.cheque_number} overdue by {days_overdue} days")
        except Exception as e:
            logger.error(f"Failed to check cheque status: {e}")

    @event.listens_for(Cheque, "after_update")
    def _auto_log_status_change(mapper, connection, target):
        try:
            if target.status in ["cleared", "bounced"]:
                status_ar = gettext("تم الصرف") if target.status == "cleared" else gettext("مرتد")
                logger.info(f"Cheque {target.cheque_number} status changed to: {status_ar}")
        except Exception as e:
            logger.error(f"Failed to log cheque status change: {e}")
