"""
SQLAlchemy Event Listeners - thin registrations delegating to service layer
"""

import json
import logging
import warnings
from datetime import UTC, datetime

from sqlalchemy import event

from config import ai_orm_listeners_enabled

logger = logging.getLogger(__name__)

_ADVANCED_SALE_LISTENER_ALLOWED = False

# ── Idempotency guard ────────────────────────────────────────────────────
# register_all_listeners() runs inside the app factory; the factory executes
# once per app instance (and hundreds of times across the test-suite). The
# listeners attach to GLOBAL model classes, so every extra call would stack
# duplicate hooks. Each group registers at most once per process.
_LISTENER_GROUPS_REGISTERED: set = set()


def _mark(group: str) -> bool:
    """Return True the first time a listener group is registered."""
    if group in _LISTENER_GROUPS_REGISTERED:
        logger.info("Listener group %r already registered — skipping duplicate", group)
        return False
    _LISTENER_GROUPS_REGISTERED.add(group)
    return True


def register_all_listeners():
    register_sale_listeners()
    register_receipt_listeners()
    register_purchase_listeners()
    register_payment_listeners()
    register_branch_listeners()
    register_stock_movement_listeners()
    register_cheque_listeners()
    register_product_return_listeners()
    register_expense_listeners()
    register_gl_listeners()
    register_validation_listeners()
    register_audit_listeners()
    if ai_orm_listeners_enabled():
        warnings.warn(
            "Experimental AI ORM listeners enabled — DO NOT USE IN PRODUCTION",
            RuntimeWarning,
            stacklevel=2,
        )
        register_ai_listeners()
        register_neural_training_listeners()
    else:
        logger.info("AI ORM listeners skipped (AI_ORM_LISTENERS_ENABLED=false or production default)")
    register_automatic_gl_listeners()
    logger.info(
        "[OK] Event listeners registered (core + validation + audit; AI=%s)",
        ai_orm_listeners_enabled(),
    )


def register_sale_listeners():
    if not _mark("sale"):
        return
    from models import Sale

    @event.listens_for(Sale, "after_insert")
    @event.listens_for(Sale, "after_update")
    def _h(mapper, connection, target):
        if not target.is_active or target.status == "cancelled":
            return
        try:
            logger.debug("Sale %s changed for customer %s", target.sale_number, target.customer_id)
        except Exception:
            logger.warning("Failed to log sale change", exc_info=True)

    @event.listens_for(Sale, "after_delete")
    def _h2(mapper, connection, target):
        try:
            logger.info("Sale %s deleted", getattr(target, "sale_number", None))
        except Exception:
            # A listener must never hide the traceback of a genuine failure.
            logger.warning(
                "Failed to log sale deletion for %s",
                getattr(target, "sale_number", None),
                exc_info=True,
            )


def register_receipt_listeners():
    if not _mark("receipt"):
        return
    from models.receipt import Receipt

    @event.listens_for(Receipt, "after_insert")
    def _h(mapper, connection, target):
        try:
            logger.info(
                "Receipt %s created - amount: %s %s for customer %s",
                target.receipt_number,
                target.amount_aed,
                getattr(target, "base_currency", None) or getattr(target, "currency", None) or "ILS",
                target.customer_id,
            )
        except Exception:
            logger.warning(
                "Failed to log receipt %s",
                getattr(target, "receipt_number", None),
                exc_info=True,
            )

    @event.listens_for(Receipt, "before_delete")
    def _h2(mapper, connection, target):
        logger.warning(f"Attempted to delete receipt {target.receipt_number} - use cancellation instead")


def register_purchase_listeners():
    if not _mark("purchase"):
        return
    from models import Purchase

    @event.listens_for(Purchase, "after_insert")
    @event.listens_for(Purchase, "after_update")
    def _h(mapper, connection, target):
        if target.status == "cancelled":
            return
        try:
            logger.debug("Purchase %s changed for supplier %s", target.purchase_number, target.supplier_id)
        except Exception:
            logger.warning("Failed to log purchase change", exc_info=True)


def register_payment_listeners():
    if not _mark("payment"):
        return
    from models import Payment

    @event.listens_for(Payment, "after_insert")
    def _h(mapper, connection, target):
        try:
            if hasattr(target, "supplier_id") and target.supplier_id:
                pn = getattr(target, "payment_number", target.id)
                logger.info(f"Payment {pn} created - amount: {target.amount_aed} {getattr(target, 'base_currency', None) or getattr(target, 'currency', None) or 'ILS'} to supplier {target.supplier_id}")
        except Exception:
            logger.warning(
                "Failed to log payment %s",
                getattr(target, "payment_number", None),
                exc_info=True,
            )


def register_branch_listeners():
    if not _mark("branch"):
        return
    from services.branch_audit_service import register_branch_event_listeners

    register_branch_event_listeners()


def register_stock_movement_listeners():
    if not _mark("stock_movement"):
        return
    from decimal import Decimal

    from models import StockMovement

    @event.listens_for(StockMovement, "after_insert")
    def _h(mapper, connection, target):
        try:
            movement_type_ar = {
                "sale": "بيع (خروج)",
                "purchase": "شراء (دخول)",
                "adjustment": "تعديل",
                "return": "إرجاع",
                "transfer": "نقل",
            }.get(target.movement_type, target.movement_type)
            quantity_change = target.quantity or Decimal("0")
            logger.info(
                "Stock Movement: %s | Product #%s | Qty: %s | Ref: %s-%s",
                movement_type_ar,
                target.product_id,
                abs(quantity_change),
                target.reference_type,
                target.reference_id,
            )
        except Exception:
            logger.error("Failed to log stock movement", exc_info=True)


def register_cheque_listeners():
    if not _mark("cheque"):
        return
    from services.cheque_service import register_cheque_event_listeners

    register_cheque_event_listeners()


def register_product_return_listeners():
    if not _mark("product_return"):
        return
    from models import ProductReturn

    @event.listens_for(ProductReturn, "after_insert")
    def _h(mapper, connection, target):
        try:
            if target.status == "approved":
                logger.info(f"Product return {target.return_number} approved - stock will be updated via StockMovement")
        except Exception:
            logger.error(
                "Failed to process product return %s",
                getattr(target, "return_number", None),
                exc_info=True,
            )


def register_expense_listeners():
    if not _mark("expense"):
        return
    from models import Expense

    @event.listens_for(Expense, "after_insert")
    @event.listens_for(Expense, "after_update")
    def _h(mapper, connection, target):
        try:
            if target.is_active:
                logger.info(f"Expense recorded: {target.amount_aed} {getattr(target, 'base_currency', None) or getattr(target, 'currency', None) or 'ILS'} - Category: {target.category_id}")
        except Exception:
            logger.error("Failed to log expense", exc_info=True)


def register_gl_listeners():
    if not _mark("gl"):
        return
    from services.gl_auto_service import register_gl_event_listeners

    register_gl_event_listeners()


def register_validation_listeners():
    if not _mark("validation"):
        return
    from services.gl_auto_service import register_validation_event_listeners

    register_validation_event_listeners()


def _audit_outbox_payload(target, table_name: str, label=None) -> dict:
    """Build the same payload shape ``LoggingCore.log_audit`` queues on failure."""
    from services.logging_core import _get_request_context

    try:
        ctx = _get_request_context()
    except Exception:
        logger.warning("Failed to resolve request context for the delete audit outbox", exc_info=True)
        ctx = {}
    tenant_id = getattr(target, "tenant_id", None)
    if tenant_id is None:
        tenant_id = ctx.get("tenant_id")
    changes = {"label": label} if label is not None else None
    return {
        "tenant_id": tenant_id,
        "user_id": ctx.get("user_id"),
        "action": "delete",
        "table_name": table_name,
        "record_id": getattr(target, "id", None),
        "changes": json.dumps(changes, ensure_ascii=False, default=str) if changes else None,
        "ip_address": ctx.get("ip"),
        "user_agent": ctx.get("ua"),
        "created_at": datetime.now(UTC).isoformat(),
    }


def _write_audit_delete_row(connection, target, table_name: str, label=None) -> None:
    """Insert an ``audit_logs`` row for a hard delete on the SAME transaction.

    Uses the mapper-event connection (session operations are unsafe mid-flush)
    wrapped in a savepoint, so a failed insert can only undo that savepoint and
    never aborts the caller's outer transaction. A failed audit insert is
    logged with ``exc_info`` and skipped when the durable audit outbox accepts
    the row: the business delete then commits normally. Only when neither sink
    accepts the row is the original error re-raised — the documented fail-closed
    contract for a hard delete, which must never commit without an audit trail.
    """
    from models.audit import AuditLog

    stmt = AuditLog.__table__.insert().values(
        tenant_id=getattr(target, "tenant_id", None),
        action="delete",
        table_name=table_name,
        record_id=getattr(target, "id", None),
        changes={"label": label} if label is not None else None,
    )
    try:
        with connection.begin_nested():
            connection.execute(stmt)
    except Exception:
        try:
            from services.logging_core import _AUDIT_OUTBOX_KIND, LoggingCore

            queued = LoggingCore._append_outbox(_AUDIT_OUTBOX_KIND, _audit_outbox_payload(target, table_name, label))
        except Exception:
            # The outbox itself is broken — record why before failing closed.
            logger.error("Failed to queue %s delete audit to the durable outbox", table_name, exc_info=True)
            queued = False
        if queued:
            logger.warning(
                "audit row insert failed for %s; queued to durable audit outbox",
                table_name,
                exc_info=True,
            )
            return
        logger.error(
            "audit row insert failed for %s and the durable outbox is unavailable; delete must roll back",
            table_name,
            exc_info=True,
        )
        raise
    logger.debug("audit_logs delete row written for %s#%s", table_name, getattr(target, "id", None))


def register_audit_listeners():
    if not _mark("audit"):
        return
    from models import Payment, Purchase, Sale
    from models.receipt import Receipt

    @event.listens_for(Sale, "after_delete")
    def _h1(mapper, connection, target):
        logger.warning(f"DELETED: Sale {target.sale_number} - Amount: {target.amount_aed} {getattr(target, 'base_currency', None) or getattr(target, 'currency', None) or 'ILS'}")
        _write_audit_delete_row(connection, target, "sales", getattr(target, "sale_number", None))

    @event.listens_for(Purchase, "after_delete")
    def _h2(mapper, connection, target):
        logger.warning(f"DELETED: Purchase {target.purchase_number} - Amount: {target.amount_aed} {getattr(target, 'base_currency', None) or getattr(target, 'currency', None) or 'ILS'}")
        _write_audit_delete_row(connection, target, "purchases", getattr(target, "purchase_number", None))

    @event.listens_for(Receipt, "after_delete")
    def _h3(mapper, connection, target):
        logger.warning(f"DELETED: Receipt {target.receipt_number} - Amount: {target.amount_aed} {getattr(target, 'base_currency', None) or getattr(target, 'currency', None) or 'ILS'}")
        _write_audit_delete_row(connection, target, "receipts", getattr(target, "receipt_number", None))

    @event.listens_for(Payment, "after_delete")
    def _h4(mapper, connection, target):
        logger.warning(f"DELETED: Payment - Amount: {target.amount_aed} {getattr(target, 'base_currency', None) or getattr(target, 'currency', None) or 'ILS'}")
        _write_audit_delete_row(connection, target, "payments", None)


def register_ai_listeners():
    if not _mark("ai"):
        return
    from services.events_ai_service import register_ai_event_listeners

    register_ai_event_listeners()


def register_neural_training_listeners():
    if not _mark("neural_training"):
        return
    from services.events_ai_service import register_neural_event_listeners

    register_neural_event_listeners()


def register_automatic_gl_listeners():
    logger.info("Automatic GL listeners skipped - relying on Service layer for accurate GL entries")


def register_advanced_sale_listener():
    if not _ADVANCED_SALE_LISTENER_ALLOWED:
        logger.warning(
            "register_advanced_sale_listener() is legacy/disabled; "
            "use sale_service / payment_service for balance updates."
        )
        return
    if not _mark("advanced_sale"):
        return
    from datetime import datetime
    from decimal import Decimal

    from models import Customer, Sale

    @event.listens_for(Sale, "after_insert")
    @event.listens_for(Sale, "after_update")
    def advanced_auto_update_customer_balance(mapper, connection, target):
        if not target.is_active or target.status == "cancelled":
            return
        try:
            sales = connection.execute(
                Sale.__table__.select().where(
                    Sale.customer_id == target.customer_id,
                    Sale.status == "confirmed",
                    Sale.is_active,
                )
            ).fetchall()
            new_balance = sum(
                (sale.amount_aed or Decimal("0")) - (sale.paid_amount_aed or Decimal("0")) for sale in sales
            )
            connection.execute(
                Customer.__table__.update()
                .where(Customer.id == target.customer_id)
                .values(balance=new_balance, updated_at=datetime.now(UTC))
            )
            logger.info("Auto-updated customer %s balance to %s %s", target.customer_id, new_balance, getattr(target, "base_currency", None) or getattr(target, "currency", None) or "ILS")
        except Exception:
            logger.error(
                "Failed to auto-update customer %s balance",
                getattr(target, "customer_id", None),
                exc_info=True,
            )
            # A financial event listener must not silently swallow a failure;
            # propagate so the surrounding transaction can roll back.
            raise
