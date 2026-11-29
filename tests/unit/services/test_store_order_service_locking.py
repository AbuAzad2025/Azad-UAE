"""Wave 5E / T-F09 — ``StoreOrderService._locked_sale`` row locking.

The defect was ``db.session.refresh(sale)`` after the lock (which discards
caller mutations) combined with a DEBUG-only swallow of the refresh failure and
a "row not visible -> proceed unlocked" branch. The fix re-queries the Sale by
id inside the lock and returns that object; genuine failures propagate.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import OperationalError

from extensions import db
from services.store_order_service import StoreOrderService


def _owner_session():
    """The Session that owns the fixture Sale (may differ from db.session())."""
    return db.session()


class TestLockedSaleReturnsFreshInstance:
    def test_caller_fields_and_status_are_preserved(self, db_session, online_sale):
        # These values are only in memory (not flushed). A refresh would wipe
        # them — the old defect — and the guard below would see the DB status
        # instead of the caller's status.
        online_sale.checkout_gateway_ref = "GW-CALLER"
        online_sale.status = "cancelled"

        locked = StoreOrderService._locked_sale(online_sale)

        assert locked is online_sale
        assert locked.checkout_gateway_ref == "GW-CALLER"
        assert locked.status == "cancelled"

    def test_returns_the_requeried_object(self, mocker, online_sale):
        sess = _owner_session()
        mocker.patch.object(sess, "execute", return_value=MagicMock(first=lambda: object()))
        requeried = MagicMock(name="requeried-sale")
        query = MagicMock()
        query.filter.return_value.first.return_value = requeried
        mocker.patch.object(sess, "query", return_value=query)

        assert StoreOrderService._locked_sale(online_sale) is requeried
        query.filter.assert_called_once()

    def test_missing_row_refuses_stale_in_memory_object(self, mocker, online_sale):
        sess = _owner_session()
        mocker.patch.object(sess, "execute", return_value=MagicMock(first=lambda: None))

        with pytest.raises(ValueError, match="لم يعد الطلب"):
            StoreOrderService._locked_sale(online_sale)

    def test_requery_failure_propagates(self, mocker, online_sale):
        sess = _owner_session()
        mocker.patch.object(sess, "execute", return_value=MagicMock(first=lambda: object()))
        query = MagicMock()
        query.filter.return_value.first.side_effect = RuntimeError("requery failed")
        mocker.patch.object(sess, "query", return_value=query)

        with pytest.raises(RuntimeError, match="requery failed"):
            StoreOrderService._locked_sale(online_sale)

    def test_lock_failure_propagates(self, mocker, online_sale):
        sess = _owner_session()
        savepoint = MagicMock()
        mocker.patch.object(sess, "begin_nested", return_value=savepoint)
        err = OperationalError("SELECT ... FOR UPDATE", {}, Exception("still locked"))
        mocker.patch.object(sess, "execute", side_effect=err)

        with pytest.raises(OperationalError):
            StoreOrderService._locked_sale(online_sale)
        assert savepoint.rollback.call_count == 3
        savepoint.commit.assert_not_called()
