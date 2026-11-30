"""Audit-row persistence for hard-delete ORM events (models/events.py → audit_logs).

The delete listeners are registered globally by the app factory; these tests
prove real ORM deletes write audit_logs rows (tenant-aware) and that a delete
can never commit without one: the durable audit outbox is the fallback and a
total failure re-raises so the delete rolls back.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True)
def _app_ctx(app):
    with app.app_context():
        yield


@pytest.fixture(autouse=True)
def _branch_mapping_stub(mocker):
    """Unit fixtures have no branch-level GL mapping; keep the branch listener
    from blocking creation of the sale used by the delete tests."""
    mocker.patch(
        "services.branch_audit_service.resolve_account_code_on_connection",
        side_effect=lambda _connection, _tenant_id, concept_code, branch_id=None: (
            "1110" if concept_code == "CASH" else "1120"
        ),
    )


class TestSaleDeleteAuditRow:
    def test_delete_writes_tenant_scoped_audit_row(self, db_session, sample_sale):
        from models import AuditLog

        sale_id, tenant_id, sale_number = sample_sale.id, sample_sale.tenant_id, sample_sale.sale_number

        db_session.delete(sample_sale)
        db_session.flush()

        row = (
            AuditLog.query.filter_by(action="delete", table_name="sales", record_id=sale_id)
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert row is not None
        assert row.tenant_id == tenant_id
        assert row.changes and row.changes.get("label") == sale_number

    def test_file_logging_still_fires_alongside_audit_row(self, db_session, sample_sale, mocker):
        from models import AuditLog

        warn = mocker.patch("models.events.logger.warning")
        sale_id = sample_sale.id

        db_session.delete(sample_sale)
        db_session.flush()

        assert warn.called
        assert AuditLog.query.filter_by(action="delete", table_name="sales", record_id=sale_id).count() >= 1


class TestReceiptDeleteAuditRow:
    def test_receipt_delete_writes_audit_row(self, db_session, sample_tenant, sample_customer):
        from models import AuditLog
        from models.receipt import Receipt

        receipt = Receipt(
            tenant_id=sample_tenant.id,
            customer_id=sample_customer.id,
            receipt_number=f"RCV-AUD-{datetime.now(UTC).timestamp()}",
            receipt_date=datetime.now(UTC),
            amount_aed=Decimal("25.000"),
            amount=Decimal("25.000"),
            currency="AED",
            exchange_rate=1,
            payment_method="cash",
            payment_confirmed=True,
        )
        db_session.add(receipt)
        db_session.flush()
        receipt_id, tenant_id = receipt.id, receipt.tenant_id

        db_session.delete(receipt)
        db_session.flush()

        row = (
            AuditLog.query.filter_by(action="delete", table_name="receipts", record_id=receipt_id)
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert row is not None
        assert row.tenant_id == tenant_id
        assert row.changes and row.changes["label"].startswith("RCV-AUD-")


class TestListenerFailureIsolation:
    @pytest.fixture
    def _captured_handlers(self, mocker):
        handlers = {}

        def listens_for(model, _event):
            def decorator(fn):
                handlers.setdefault(model.__name__, []).append(fn)
                return fn

            return decorator

        mocker.patch("sqlalchemy.event.listens_for", side_effect=listens_for)
        return handlers

    @staticmethod
    def _sale_target():
        return SimpleNamespace(id=9, tenant_id=1, sale_number="S-FAIL", amount_aed=Decimal("1"))

    def test_savepoint_failure_queues_durable_outbox(self, _captured_handlers, mocker):
        from models.events import register_audit_listeners

        queued = mocker.patch("services.logging_core.LoggingCore._append_outbox", return_value=True)
        warning = mocker.patch("models.events.logger.warning")
        register_audit_listeners()

        connection = MagicMock()
        connection.begin_nested.side_effect = RuntimeError("savepoint exploded")

        # No exception: the row is durably queued instead of lost.
        for handler in _captured_handlers["Sale"]:
            handler(None, connection, self._sale_target())

        queued.assert_called_once()
        kind, payload = queued.call_args.args
        assert kind == "audit"
        assert payload["tenant_id"] == 1
        assert payload["action"] == "delete"
        assert payload["table_name"] == "sales"
        assert payload["record_id"] == 9
        assert "S-FAIL" in payload["changes"]
        assert warning.call_args.kwargs.get("exc_info") is True

    def test_outbox_failure_reraises_and_blocks_delete(self, _captured_handlers, mocker):
        from models.events import register_audit_listeners

        mocker.patch("services.logging_core.LoggingCore._append_outbox", return_value=False)
        mocker.patch("models.events.logger.warning")
        register_audit_listeners()

        connection = MagicMock()
        connection.begin_nested.side_effect = RuntimeError("savepoint exploded")

        with pytest.raises(RuntimeError, match="savepoint exploded"):
            for handler in _captured_handlers["Sale"]:
                handler(None, connection, self._sale_target())

    def test_insert_failure_fails_closed_for_purchase_and_payment(self, _captured_handlers, mocker):
        import contextlib

        from models.events import register_audit_listeners

        mocker.patch("services.logging_core.LoggingCore._append_outbox", return_value=False)
        mocker.patch("models.events.logger.warning")
        register_audit_listeners()

        connection = MagicMock()
        connection.begin_nested.return_value = contextlib.nullcontext()
        connection.execute.side_effect = RuntimeError("insert exploded")

        targets = {
            "Purchase": SimpleNamespace(
                id=10,
                tenant_id=2,
                purchase_number="P-X",
                amount_aed=Decimal("1"),
            ),
            "Payment": SimpleNamespace(id=11, tenant_id=2, amount_aed=Decimal("1")),
        }
        for name, target in targets.items():
            for handler in _captured_handlers[name]:
                with pytest.raises(RuntimeError, match="insert exploded"):
                    handler(None, connection, target)


class TestFailedAuditInsertDoesNotRollBackBusinessWrite:
    def test_delete_commits_when_audit_insert_fails_but_outbox_accepts_it(self, db_session, sample_sale, mocker):
        """A failed audit savepoint is logged and skipped; the business
        delete still commits because the durable outbox owns the trail.
        """
        from sqlalchemy import text

        from models import AuditLog, Sale
        from services.logging_core import LoggingCore

        sale_id = sample_sale.id

        class _BrokenInsert:
            def values(self, **_kwargs):
                return text("INSERT INTO audit_logs (definitely_missing_column) VALUES (1)")

        mocker.patch.object(AuditLog.__table__, "insert", side_effect=lambda: _BrokenInsert())
        queued = mocker.patch.object(LoggingCore, "_append_outbox", return_value=True)
        mocker.patch("models.events.logger.warning")

        db_session.delete(sample_sale)
        db_session.flush()

        assert db_session.get(Sale, sale_id) is None
        queued.assert_called_once()
        kind, payload = queued.call_args.args
        assert kind == "audit"
        assert payload["action"] == "delete"
        assert payload["table_name"] == "sales"
        assert payload["record_id"] == sale_id


class TestHardDeleteRequiresAudit:
    def test_delete_rolls_back_when_audit_and_outbox_both_fail(self, db_session, sample_sale, mocker):
        """A hard delete cannot commit when neither audit sink accepts the row."""
        from sqlalchemy import text

        from models import AuditLog, Sale
        from services.logging_core import LoggingCore

        sale_id, tenant_id = sample_sale.id, sample_sale.tenant_id

        class _BrokenInsert:
            def values(self, **_kwargs):
                return text("INSERT INTO audit_logs (definitely_missing_column) VALUES (1)")

        mocker.patch.object(AuditLog.__table__, "insert", side_effect=lambda: _BrokenInsert())
        mocker.patch.object(LoggingCore, "_append_outbox", return_value=False)
        mocker.patch("models.events.logger.warning")

        savepoint = db_session.begin_nested()
        db_session.delete(sample_sale)
        with pytest.raises(Exception):
            db_session.flush()
        savepoint.rollback()

        assert db_session.get(Sale, sale_id) is not None
        assert (
            AuditLog.query.filter_by(
                action="delete", table_name="sales", record_id=sale_id, tenant_id=tenant_id
            ).count()
            == 0
        )
