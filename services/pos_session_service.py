"""POS session service - session and shift management."""

from __future__ import annotations

import logging

from extensions import db

logger = logging.getLogger(__name__)


class PosSessionService:
    """Pure business logic for POS session operations. Uses flush only — callers manage transactions."""

    @staticmethod
    def update_session_totals(
        session,
        sale,
        payment_data=None,
        payments_data=None,
        payment_currency=None,
        payment_exchange_rate=1,
        tenant_id=None,
    ):
        """Update session totals after a sale."""
        from decimal import Decimal

        from utils.currency_utils import convert_and_quantize_aed, resolve_tenant_base_currency

        payment_currency = payment_currency or resolve_tenant_base_currency(tenant_id=tenant_id)

        session.total_sales = Decimal(str(session.total_sales or 0)) + Decimal(str(sale.total_amount or 0))
        if payment_data and payment_data.get("payment_method") == "cash":
            session.total_cash_sales = Decimal(str(session.total_cash_sales or 0)) + convert_and_quantize_aed(
                payment_data.get("amount", 0),
                payment_currency,
                payment_exchange_rate,
                tenant_id=tenant_id,
            )
        if payments_data:
            for tender_chunk in payments_data:
                _accumulate_session_tender_atomic(session, tender_chunk, tenant_id)
        db.session.add(session)

    @staticmethod
    def create_shift(tenant_id: int, branch_id: int | None = None, user_id: int | None = None, starting_cash=0):
        """Create a new POS shift."""
        from models import PosShift

        shift = PosShift(
            tenant_id=tenant_id,
            user_id=user_id,
            starting_cash=starting_cash,
            status=PosShift.SHIFT_OPEN,
        )
        db.session.add(shift)
        return shift


def _accumulate_session_tender(session, tender_chunk, tenant_id=None):
    """Accumulate tender amounts into session totals (atomic variant)."""
    _accumulate_session_tender_atomic(session, tender_chunk, tenant_id)


def _accumulate_session_tender_atomic(session, tender_chunk, tenant_id=None):
    """Accumulate tender amounts into session totals using SQL-level atomic updates.

    This avoids lost updates under concurrency by using UPDATE ... SET col = col + :val
    instead of read-modify-write in Python.
    """
    from decimal import Decimal

    from models.pos_session import PosSession
    from utils.currency_utils import convert_and_quantize_aed, resolve_tenant_base_currency

    method = tender_chunk.get("payment_method", "cash")
    amount = Decimal(str(tender_chunk.get("amount", 0)))
    currency = tender_chunk.get("currency") or resolve_tenant_base_currency(tenant_id=tenant_id)
    rate = Decimal(str(tender_chunk.get("exchange_rate", 1)))
    amount_aed = convert_and_quantize_aed(amount, currency, rate, tenant_id=tenant_id)

    # Use the caller's transaction (db.session.execute + flush). A separate
    # engine connection would block on the SELECT FOR UPDATE row lock the
    # route holds inside atomic_transaction, deadlocking the checkout.
    if method == "cash":
        from sqlalchemy import update as _sa_update

        _pre = Decimal(str(session.total_cash_sales or 0))
        db.session.execute(
            _sa_update(PosSession)
            .where(
                PosSession.id == session.id,
                PosSession.tenant_id
                == int(tenant_id if tenant_id is not None else getattr(session, "tenant_id", 0) or 0),
            )
            .values(total_cash_sales=PosSession.__table__.c.total_cash_sales + amount_aed),
            execution_options={"synchronize_session": False},
        )
        session.__dict__["total_cash_sales"] = _pre + amount_aed
        db.session.flush()
    elif method in ("card", "bank_transfer", "e_wallet"):
        from sqlalchemy import update as _sa_update

        _pre = Decimal(str(session.total_card_sales or 0))
        db.session.execute(
            _sa_update(PosSession)
            .where(
                PosSession.id == session.id,
                PosSession.tenant_id
                == int(tenant_id if tenant_id is not None else getattr(session, "tenant_id", 0) or 0),
            )
            .values(total_card_sales=PosSession.__table__.c.total_card_sales + amount_aed),
            execution_options={"synchronize_session": False},
        )
        session.__dict__["total_card_sales"] = _pre + amount_aed
        db.session.flush()
    # Unknown methods are not accumulated: total_sales is set separately by
    # the sale amount in pos_checkout_service, so adding a tender here would
    # double-count.
