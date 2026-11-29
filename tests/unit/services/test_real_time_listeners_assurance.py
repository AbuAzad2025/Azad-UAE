"""Real-time accounting listeners: durable outbox, post-commit dispatch, SSE.

T-15/F-07: a mapper event must never touch ``db.session`` mid-flush, every
durable event is written in the caller's transaction, and dispatch happens only
after commit. This file pins those invariants plus the SSE read path.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest


class FakeConnection:
    """Stands in for the SQLAlchemy Connection handed to a mapper event."""

    def __init__(self, *, fail=False):
        self.statements = []
        self.fail = fail

    def execute(self, statement):
        if self.fail:
            raise RuntimeError("connection lost")
        self.statements.append(statement)
        return MagicMock()

    @property
    def params(self):
        return [dict(statement.compile().params) for statement in self.statements]


class ExplodingSession:
    def __getattr__(self, name):
        raise AssertionError(f"db.session.{name} used inside a flush handler")


class ScalarSession:
    """Minimal Session stub for post-commit projections."""

    def __init__(self, values=(), *, fail=False):
        self.values = list(values)
        self.fail = fail
        self.statements = []

    def execute(self, statement):
        if self.fail:
            raise RuntimeError("read failed")
        self.statements.append(statement)
        result = MagicMock()
        result.scalar_one.return_value = self.values.pop(0)
        return result


def _audit_row(*, row_id=7, event_type="journal_entry_created", payload=None, tenant_id=11, user_id=4, changes=None):
    row = MagicMock()
    row.id = row_id
    row.table_name = event_type
    row.action = "realtime_accounting_event"
    row.tenant_id = tenant_id
    row.user_id = user_id
    row.created_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    if changes is None:
        changes = {"schema": 1, "event_key": f"key-{row_id}", "event_type": event_type, "payload": payload or {}}
    row.changes = changes
    return row


def _stream(mocker):
    from services import real_time_listeners as rtl

    stream = rtl.AccountingEventStream()
    mocker.patch.object(rtl, "accounting_event_stream", stream)
    return stream


@pytest.fixture
def reset_cursor(mocker):
    from services import real_time_listeners as rtl

    mocker.patch.object(rtl, "_last_seen_event_id", 0)
    mocker.patch.object(rtl, "_has_pending_durable_events", True)
    return rtl


@pytest.fixture
def no_db_session(mocker):
    from services import real_time_listeners as rtl

    mocker.patch.object(rtl, "db", SimpleNamespace(session=ExplodingSession()))
    mocker.patch.object(rtl, "_has_pending_durable_events", False)
    return rtl


@pytest.fixture
def captured_listeners(mocker):
    from services import real_time_listeners as rtl

    callbacks = {}
    mocker.patch.object(rtl.event, "contains", return_value=False)

    def record(target, name, handler):
        callbacks[f"{target}:{name}"] = handler

    mocker.patch.object(rtl.event, "listen", side_effect=record)
    original = rtl.RealTimeAccountingListeners._listeners_registered
    rtl.RealTimeAccountingListeners._listeners_registered = False
    try:
        rtl.RealTimeAccountingListeners.setup_listeners()
    finally:
        rtl.RealTimeAccountingListeners._listeners_registered = original
    return callbacks


class TestRegistration:
    def test_idempotent_registration(self, mocker):
        from services import real_time_listeners as rtl

        original = rtl.RealTimeAccountingListeners._listeners_registered
        rtl.RealTimeAccountingListeners._listeners_registered = False
        mocker.patch.object(rtl.event, "contains", return_value=False)
        listen = mocker.patch.object(rtl.event, "listen")
        try:
            rtl.RealTimeAccountingListeners.setup_listeners()
            first = listen.call_count
            assert first == 8  # six mapper events + after_commit + after_rollback
            rtl.RealTimeAccountingListeners.setup_listeners()
            assert listen.call_count == first
        finally:
            rtl.RealTimeAccountingListeners._listeners_registered = original

    def test_existing_listeners_are_not_registered_twice(self, mocker):
        from services import real_time_listeners as rtl

        original = rtl.RealTimeAccountingListeners._listeners_registered
        rtl.RealTimeAccountingListeners._listeners_registered = False
        mocker.patch.object(rtl.event, "contains", return_value=True)
        listen = mocker.patch.object(rtl.event, "listen")
        try:
            rtl.RealTimeAccountingListeners.setup_listeners()
            listen.assert_not_called()
        finally:
            rtl.RealTimeAccountingListeners._listeners_registered = original

    def test_after_commit_and_rollback_are_registered_explicitly(self, captured_listeners, mocker):
        from services import real_time_listeners as rtl

        keys = [key for key in captured_listeners if "after_commit" in key or "after_rollback" in key]
        assert len(keys) == 2
        assert any("after_commit" in key for key in keys)
        assert any("after_rollback" in key for key in keys)
        assert rtl._after_commit_dispatch in captured_listeners.values()
        assert rtl._discard_pending_events in captured_listeners.values()

    @pytest.mark.parametrize(
        ("model_name", "event_name", "handler_name"),
        [
            ("GLJournalEntry", "after_insert", "_on_journal_entry_created"),
            ("GLJournalEntry", "after_update", "_on_journal_entry_updated"),
            ("GLJournalLine", "after_insert", "_on_journal_line_created"),
            ("GLAccount", "after_update", "_on_account_updated"),
            ("AdvancedExpense", "after_insert", "_on_expense_created"),
            ("Cheque", "after_update", "_on_cheque_updated"),
        ],
    )
    def test_mapper_adapter_passes_connection(self, captured_listeners, mocker, model_name, event_name, handler_name):
        from services import real_time_listeners as rtl

        handlers = {
            "GLJournalEntry": rtl.GLJournalEntry,
            "GLJournalLine": rtl.GLJournalLine,
            "GLAccount": rtl.GLAccount,
            "AdvancedExpense": rtl.AdvancedExpense,
            "Cheque": rtl.Cheque,
        }
        key = f"{handlers[model_name]}:{event_name}"
        target = SimpleNamespace(id=1)
        connection = FakeConnection()
        mocked = mocker.patch.object(rtl.RealTimeAccountingListeners, handler_name)
        captured_listeners[key](None, connection, target)
        mocked.assert_called_once_with(target, connection)

    def test_discard_pending_events_is_a_noop(self):
        from services.real_time_listeners import _discard_pending_events

        assert _discard_pending_events(MagicMock()) is None


class TestFlushHandlersNeverUseSession:
    @pytest.mark.parametrize(
        ("handler", "target"),
        [
            (
                "_on_journal_entry_created",
                SimpleNamespace(
                    id=1,
                    tenant_id=11,
                    created_by=4,
                    entry_number="JE-1",
                    description="post",
                    total_debit=Decimal("100"),
                    entry_type="manual",
                    entry_date=datetime(2026, 1, 1, tzinfo=UTC),
                ),
            ),
            (
                "_on_journal_entry_updated",
                SimpleNamespace(
                    id=1,
                    tenant_id=11,
                    created_by=4,
                    entry_number="JE-1",
                    is_posted=True,
                    is_reversed=False,
                    updated_at=datetime(2026, 2, 1, tzinfo=UTC),
                ),
            ),
            (
                "_on_journal_line_created",
                SimpleNamespace(
                    id=2,
                    tenant_id=11,
                    entry_id=2,
                    account_id=5,
                    account=None,
                    debit=Decimal("10"),
                    credit=Decimal("0"),
                    description="line",
                ),
            ),
            (
                "_on_account_updated",
                SimpleNamespace(
                    id=5,
                    tenant_id=11,
                    code="1100",
                    full_name="1100 - Cash",
                    updated_at=datetime(2026, 3, 1, tzinfo=UTC),
                ),
            ),
            (
                "_on_expense_created",
                SimpleNamespace(
                    id=3,
                    tenant_id=11,
                    created_by=4,
                    expense_number="EXP-1",
                    description_ar="مصروف",
                    amount_aed=Decimal("200"),
                    category_id=8,
                    category=None,
                    tax_amount=Decimal("5"),
                    customs_amount=Decimal("0"),
                    requires_approval=True,
                ),
            ),
            (
                "_on_cheque_updated",
                SimpleNamespace(
                    id=4,
                    tenant_id=11,
                    user_id=4,
                    cheque_bank_number="CHQ-1",
                    status="cleared",
                    amount_aed=Decimal("500"),
                    cheque_type="incoming",
                    updated_at=datetime(2026, 4, 1, tzinfo=UTC),
                ),
            ),
        ],
    )
    def test_handler_writes_durable_row_without_session(self, no_db_session, handler, target):
        connection = FakeConnection()
        getattr(no_db_session.RealTimeAccountingListeners, handler)(target, connection)
        assert len(connection.statements) == 1
        assert no_db_session._has_pending_durable_events is True
        params = connection.params[0]
        assert params["tenant_id"] == target.tenant_id
        assert params["user_id"] in (4, None)
        assert params["action"] == "realtime_accounting_event"
        changes = json.loads(params["changes"])
        assert changes["event_key"]
        assert changes["event_type"] == handler.removeprefix("_on_").replace("_created", "_created").replace(
            "_updated", "_updated"
        )
        assert isinstance(changes["payload"], dict)

    def test_persist_failure_is_logged_and_reraised(self, no_db_session, mocker, capsys):
        from services import real_time_listeners as rtl

        warning = mocker.patch.object(rtl.logger, "warning")
        entry = SimpleNamespace(
            id=1,
            tenant_id=11,
            created_by=4,
            entry_number="JE-1",
            description="post",
            total_debit=Decimal("1"),
            entry_type="manual",
            entry_date=None,
        )
        with pytest.raises(RuntimeError, match="connection lost"):
            rtl.RealTimeAccountingListeners._on_journal_entry_created(entry, FakeConnection(fail=True))
        warning.assert_called_once()
        assert warning.call_args.kwargs.get("exc_info") is True
        assert capsys.readouterr().out == ""

    def test_missing_connection_is_refused(self, no_db_session):
        from services.real_time_listeners import RealTimeAccountingListeners

        entry = SimpleNamespace(
            id=1,
            tenant_id=11,
            created_by=4,
            entry_number="JE-1",
            description="post",
            total_debit=Decimal("1"),
            entry_type="manual",
            entry_date=None,
        )
        with pytest.raises(ValueError, match="connection"):
            RealTimeAccountingListeners._on_journal_entry_created(entry, None)


class TestPayloads:
    def test_journal_entry_created_payload(self, no_db_session):
        from services.real_time_listeners import RealTimeAccountingListeners

        connection = FakeConnection()
        entry = SimpleNamespace(
            id=1,
            tenant_id=11,
            created_by=4,
            entry_number="JE-1",
            description="post",
            total_debit=Decimal("100.50"),
            entry_type="manual",
            entry_date=None,
        )
        RealTimeAccountingListeners._on_journal_entry_created(entry, connection)
        payload = json.loads(connection.params[0]["changes"])["payload"]
        assert payload == {
            "entry_id": 1,
            "entry_number": "JE-1",
            "description": "post",
            "amount": 100.5,
            "type": "manual",
            "date": None,
        }

    def test_journal_line_payload_with_loaded_account(self, no_db_session):
        from services.real_time_listeners import RealTimeAccountingListeners

        connection = FakeConnection()
        account = SimpleNamespace(code="1100", full_name="1100 - Cash")
        line = SimpleNamespace(
            id=2,
            tenant_id=11,
            entry_id=2,
            account_id=5,
            account=account,
            debit=Decimal("30"),
            credit=None,
            description="debit",
        )
        RealTimeAccountingListeners._on_journal_line_created(line, connection)
        payload = json.loads(connection.params[0]["changes"])["payload"]
        assert payload["account_code"] == "1100"
        assert payload["account_name"] == "1100 - Cash"
        assert payload["debit"] == 30.0
        assert payload["credit"] == 0.0

    def test_journal_line_payload_without_account(self, no_db_session):
        from services.real_time_listeners import RealTimeAccountingListeners

        connection = FakeConnection()
        line = SimpleNamespace(
            id=2,
            tenant_id=11,
            entry_id=2,
            account_id=5,
            account=None,
            debit=0,
            credit=0,
            description="",
        )
        RealTimeAccountingListeners._on_journal_line_created(line, connection)
        payload = json.loads(connection.params[0]["changes"])["payload"]
        assert payload["account_code"] == "5"
        assert payload["account_name"] == "Unknown"

    def test_journal_line_payload_with_no_account_id(self, no_db_session):
        from services.real_time_listeners import RealTimeAccountingListeners

        connection = FakeConnection()
        line = SimpleNamespace(
            id=2, tenant_id=11, entry_id=2, account_id=None, account=None, debit=0, credit=0, description=""
        )
        RealTimeAccountingListeners._on_journal_line_created(line, connection)
        assert json.loads(connection.params[0]["changes"])["payload"]["account_code"] == "Unknown"

    def test_account_updated_payload_has_no_balance_read(self, no_db_session):
        from services.real_time_listeners import RealTimeAccountingListeners

        connection = FakeConnection()

        class Account:
            tenant_id = 11
            id = 5
            code = "1100"
            full_name = "1100 - Cash"
            updated_at = None

            def get_balance(self):
                raise AssertionError("get_balance() must not run in a flush handler")

        RealTimeAccountingListeners._on_account_updated(Account(), connection)
        payload = json.loads(connection.params[0]["changes"])["payload"]
        assert payload["needs_balance_projection"] is True
        assert "balance" not in payload

    def test_expense_payload_with_loaded_category(self, no_db_session):
        from services.real_time_listeners import RealTimeAccountingListeners

        connection = FakeConnection()
        expense = SimpleNamespace(
            id=3,
            tenant_id=11,
            created_by=4,
            expense_number="EXP-2",
            description_ar="سفر",
            amount_aed=Decimal("200"),
            category_id=8,
            category=SimpleNamespace(name_ar="سفر", approval_limit=Decimal("1000")),
            tax_amount=Decimal("5"),
            customs_amount=Decimal("0"),
            requires_approval=True,
        )
        RealTimeAccountingListeners._on_expense_created(expense, connection)
        payload = json.loads(connection.params[0]["changes"])["payload"]
        assert payload["category"] == "سفر"
        assert payload["approval_limit"] == 1000.0
        assert payload["requires_approval"] is True

    def test_cheque_payload(self, no_db_session):
        from services.real_time_listeners import RealTimeAccountingListeners

        connection = FakeConnection()
        cheque = SimpleNamespace(
            id=4,
            tenant_id=11,
            user_id=4,
            cheque_bank_number="CHQ-2",
            status="bounced",
            amount_aed=Decimal("500"),
            cheque_type="incoming",
            updated_at=None,
        )
        RealTimeAccountingListeners._on_cheque_updated(cheque, connection)
        payload = json.loads(connection.params[0]["changes"])["payload"]
        assert payload["status"] == "bounced"
        assert payload["amount"] == 500.0
        assert payload["updated_at"] is None


class TestHelpers:
    def test_number_and_stamp_edge_cases(self):
        from services.real_time_listeners import _number, _stamp

        assert _number(None) is None
        assert _number("nope") is None
        assert _number(Decimal("2.5")) == 2.5
        assert _stamp(None) is None
        assert _stamp(123) is None
        assert _stamp(datetime(2026, 1, 1, tzinfo=UTC)) == "2026-01-01T00:00:00+00:00"

    def test_loaded_attr_defers_unloaded_relationship(self):
        from models.gl import GLJournalLine
        from services.real_time_listeners import _loaded_attr

        line = GLJournalLine()
        assert _loaded_attr(line, "account", "fallback") == "fallback"
        assert _loaded_attr(SimpleNamespace(account="loaded"), "account", "fallback") == "loaded"

    def test_attribution_from_request_context(self, app, mocker):
        from services import real_time_listeners as rtl

        with app.test_request_context("/"):
            from flask import g

            g.active_tenant_id = 99
            mocker.patch.object(rtl, "current_user", SimpleNamespace(get_id=lambda: "7"))
            assert rtl._attribution(SimpleNamespace()) == (99, 7)
            g.active_tenant_id = None
            mocker.patch.object(rtl, "current_user", SimpleNamespace(get_id=lambda: "not-a-number"))
            assert rtl._attribution(SimpleNamespace()) == (None, None)

    def test_attribution_from_flush_object(self):
        from services.real_time_listeners import _attribution

        assert _attribution(SimpleNamespace(tenant_id=11, created_by=4, user_id=None)) == (11, 4)
        assert _attribution(SimpleNamespace(tenant_id=12, created_by=None, user_id=7)) == (12, 7)

    def test_decode_changes_variants(self):
        from services.real_time_listeners import _decode_changes

        assert _decode_changes({"a": 1}) == {"a": 1}
        assert _decode_changes('{"a": 2}') == {"a": 2}
        assert _decode_changes("{bad") == {}
        assert _decode_changes(["x"]) == {}

    def test_describe_prefers_payload_description(self):
        from services.real_time_listeners import _describe

        assert _describe("journal_entry_created", {}) == "قيد جديد"
        assert _describe("unknown_type", {"description": "custom"}) == "custom"
        assert _describe("unknown_type", {}) == "unknown_type"

    def test_durable_event_logs_and_reraises(self, mocker):
        from services import real_time_listeners as rtl

        warning = mocker.patch.object(rtl.logger, "warning")
        with pytest.raises(RuntimeError, match="boom"):
            with rtl._durable_event("x"):
                raise RuntimeError("boom")
        assert warning.call_args.kwargs["exc_info"] is True

    def test_notification_delivery_failure_is_logged(self, mocker, capsys):
        from services import real_time_listeners as rtl

        warning = mocker.patch.object(rtl.logger, "warning")
        mocker.patch.object(
            rtl, "accounting_event_stream", SimpleNamespace(emit_event=MagicMock(side_effect=RuntimeError("down")))
        )
        rtl.RealTimeAccountingListeners._send_notification("title", "message")
        warning.assert_called_once()
        assert warning.call_args.kwargs["exc_info"] is True
        assert capsys.readouterr().out == ""


class TestPostCommitDispatch:
    def test_events_are_emitted_after_commit_with_tenant_and_user(self, reset_cursor, mocker, capsys):
        from services import real_time_listeners as rtl

        stream = _stream(mocker)
        mocker.patch.object(
            rtl,
            "_pending_rows",
            return_value=[
                _audit_row(row_id=7, payload={"entry_id": 3, "entry_number": "JE-7"}),
            ],
        )
        stats = mocker.patch.object(rtl.RealTimeAccountingListeners, "_project_statistics")
        rtl._after_commit_dispatch(MagicMock())
        base = stream.events[0]
        assert base["type"] == "journal_entry_created"
        assert base["audit_id"] == 7
        assert base["event_key"] == "key-7"
        assert base["tenant_id"] == 11
        assert base["user_id"] == 4
        assert base["data"]["entry_id"] == 3
        assert any(event["type"] == "notification" for event in stream.events)
        stats.assert_called_once()
        assert capsys.readouterr().out == ""

    def test_dispatch_logs_exception_and_does_not_print(self, reset_cursor, mocker, capsys):
        from services import real_time_listeners as rtl

        warning = mocker.patch.object(rtl.logger, "warning")
        stream = _stream(mocker)
        mocker.patch.object(rtl, "_pending_rows", side_effect=RuntimeError("db down"))
        rtl._after_commit_dispatch(MagicMock())
        assert stream.events == []
        warning.assert_called_once()
        assert warning.call_args.kwargs["exc_info"] is True
        assert capsys.readouterr().out == ""

    def test_no_events_skips_projections(self, reset_cursor, mocker):
        from services import real_time_listeners as rtl

        mocker.patch.object(rtl, "_pending_rows", return_value=[])
        stats = mocker.patch.object(rtl.RealTimeAccountingListeners, "_project_statistics")
        rtl._after_commit_dispatch(MagicMock())
        stats.assert_not_called()

    def test_ordinary_commit_without_durable_event_does_no_work(self, mocker):
        from services import real_time_listeners as rtl

        mocker.patch.object(rtl, "_has_pending_durable_events", False)
        pending = mocker.patch.object(rtl, "_pending_rows")
        rtl._after_commit_dispatch(MagicMock())
        pending.assert_not_called()

    def test_pending_rows_reads_history_first_time_then_cursor(self, reset_cursor, mocker):
        from services import real_time_listeners as rtl

        first = _audit_row(row_id=9)
        session = MagicMock()
        session.execute.return_value.scalars.return_value = [first]
        assert rtl._pending_rows(session) == [first]
        assert rtl._last_seen_event_id == 9
        second = _audit_row(row_id=10)
        session.execute.return_value.scalars.return_value = [second]
        assert rtl._pending_rows(session) == [second]
        assert rtl._last_seen_event_id == 10

    def test_pending_rows_empty_does_not_advance_cursor(self, reset_cursor):
        from services.real_time_listeners import _pending_rows

        session = MagicMock()
        session.execute.return_value.scalars.return_value = []
        assert _pending_rows(session) == []
        assert _last_seen_value() == 0

    def test_legacy_string_changes_are_dispatched(self, reset_cursor, mocker):
        from services import real_time_listeners as rtl

        stream = _stream(mocker)
        changes = json.dumps({"event_key": "legacy", "event_type": "expense_created", "payload": {"expense_id": 1}})
        row = _audit_row(row_id=8, event_type="expense_created", changes=changes)
        mocker.patch.object(rtl, "_pending_rows", return_value=[row])
        mocker.patch.object(rtl.RealTimeAccountingListeners, "_project_statistics")
        rtl._after_commit_dispatch(MagicMock())
        assert stream.events[0]["event_key"] == "legacy"

    def test_fallback_event_type_from_row(self, reset_cursor, mocker):
        from services import real_time_listeners as rtl

        stream = _stream(mocker)
        row = _audit_row(row_id=8, changes={})
        mocker.patch.object(rtl, "_pending_rows", return_value=[row])
        mocker.patch.object(rtl.RealTimeAccountingListeners, "_project_statistics")
        rtl._after_commit_dispatch(MagicMock())
        assert stream.events[0]["type"] == "journal_entry_created"

    @pytest.mark.parametrize(
        ("event_type", "payload", "expected"),
        [
            ("journal_entry_created", {"entry_number": "J-1"}, "قيد جديد"),
            ("journal_entry_updated", {"is_posted": True, "entry_number": "J-2"}, "قيد مرحل"),
            ("journal_entry_updated", {"is_reversed": True, "entry_number": "J-3"}, "قيد معكوس"),
            ("expense_created", {"expense_number": "E-1"}, "مصروف جديد"),
            ("expense_created", {"expense_number": "E-2", "requires_approval": True}, "موافقة مطلوبة"),
            ("cheque_updated", {"status": "received", "cheque_number": "C-1"}, "تم استلام شيك وارد"),
            ("cheque_updated", {"status": "issued", "cheque_number": "C-2"}, "تم إصدار شيك صادر"),
            ("cheque_updated", {"status": "cleared", "cheque_number": "C-3"}, "تم صرف شيك"),
            ("cheque_updated", {"status": "bounced", "cheque_number": "C-4"}, "شيك مرتد"),
        ],
    )
    def test_notification_derivation(self, event_type, payload, expected):
        from services.real_time_listeners import _derive_notifications

        stream = _stream_current()
        _derive_notifications(event_type, payload)
        assert any(event["data"].get("title") == expected for event in stream.events)


def _last_seen_value():
    from services import real_time_listeners as rtl

    return rtl._last_seen_event_id


def _stream_current():
    from services.real_time_listeners import accounting_event_stream

    accounting_event_stream.events.clear()
    return accounting_event_stream


class TestProjections:
    def test_statistics_projection(self, mocker):
        from services.real_time_listeners import RealTimeAccountingListeners

        stream = _stream_current()
        session = ScalarSession([10, 6, 2])
        RealTimeAccountingListeners._project_statistics(session)
        assert len(session.statements) == 3
        stats = stream.events[0]
        assert stats["type"] == "accounting_statistics"
        assert stats["data"]["total_entries"] == 10
        assert stats["data"]["posted_entries"] == 6
        assert stats["data"]["pending_entries"] == 4

    def test_statistics_failure_is_logged(self, mocker, capsys):
        from services import real_time_listeners as rtl

        warning = mocker.patch.object(rtl.logger, "warning")
        rtl.RealTimeAccountingListeners._project_statistics(ScalarSession(fail=True))
        warning.assert_called_once()
        assert warning.call_args.kwargs["exc_info"] is True
        assert capsys.readouterr().out == ""

    def test_balance_projection_and_high_balance_event(self):
        from services.real_time_listeners import RealTimeAccountingListeners

        stream = _stream_current()
        RealTimeAccountingListeners._project_account_balance(ScalarSession([Decimal("150000")]), 5, 11)
        balance = [event for event in stream.events if event["type"] == "account_balance_updated"][0]
        assert balance["data"]["account_id"] == 5
        assert balance["data"]["new_balance"] == 150000.0
        assert any(event["data"].get("level") == "warning" for event in stream.events)

    def test_balance_projection_normal_balance_has_no_warning(self):
        from services.real_time_listeners import RealTimeAccountingListeners

        stream = _stream_current()
        RealTimeAccountingListeners._project_account_balance(ScalarSession([Decimal("50")]), 5, None)
        assert [event for event in stream.events if event["type"] == "notification"] == []

    def test_balance_projection_failure_is_logged(self, mocker, capsys):
        from services import real_time_listeners as rtl

        warning = mocker.patch.object(rtl.logger, "warning")
        rtl.RealTimeAccountingListeners._project_account_balance(ScalarSession(fail=True), 5, None)
        warning.assert_called_once()
        assert capsys.readouterr().out == ""

    def test_balance_projection_from_dispatched_rows(self, reset_cursor, mocker):
        from services import real_time_listeners as rtl

        stream = _stream(mocker)
        row = _audit_row(row_id=12, event_type="journal_line_created", payload={"account_id": 5, "entry_id": 2})
        mocker.patch.object(rtl, "_pending_rows", return_value=[row])
        session = ScalarSession([3, 6, 1, Decimal("250")])
        rtl._after_commit_dispatch(session)
        assert any(event["type"] == "account_balance_updated" for event in stream.events)


class TestAccountingEventStream:
    def test_emit_and_query(self):
        from services.real_time_listeners import AccountingEventStream

        stream = AccountingEventStream()
        received = []
        stream.add_listener(lambda event: received.append(event))
        event = stream.emit_event("sale", {"id": 1, "description": "sale"})
        assert received == [event]
        assert stream.get_recent_events(10)[0]["type"] == "sale"
        assert stream.get_events_by_type("sale")[0]["data"]["id"] == 1
        assert event["event_type"] == "sale"
        assert event["created_at"] is not None

    def test_listener_exception_is_logged(self, mocker, capsys):
        from services import real_time_listeners as rtl

        warning = mocker.patch.object(rtl.logger, "warning")
        stream = rtl.AccountingEventStream()
        stream.add_listener(lambda event: (_ for _ in ()).throw(RuntimeError("fail")))
        stream.emit_event("x", {})
        warning.assert_called_once()
        assert warning.call_args.kwargs["exc_info"] is True
        assert capsys.readouterr().out == ""

    def test_empty_events(self, mocker):
        from services import real_time_listeners as rtl

        mocker.patch.object(rtl.AccountingEventStream, "_persisted_events", return_value=[])
        stream = rtl.AccountingEventStream()
        assert stream.get_recent_events() == []
        assert stream.get_events_by_type("none") == []

    def test_invalid_limit(self, mocker):
        from services import real_time_listeners as rtl

        stream = rtl.AccountingEventStream()
        stream.emit_event("x", {})
        assert stream.get_recent_events("bad") == []

    def test_memory_events_are_not_duplicated_by_persisted_rows(self, mocker):
        from services import real_time_listeners as rtl

        stream = rtl.AccountingEventStream()
        row = _audit_row(row_id=7, changes={"event_key": "same", "event_type": "x", "payload": {}})
        stream.emit_event("x", {}, event_key="same", audit_id=7)
        mocker.patch.object(stream, "_persisted_events", return_value=[stream._row_to_event(row)])
        events = stream.get_recent_events(10)
        assert len(events) == 1

    def test_persisted_events_are_visible(self, mocker):
        from services import real_time_listeners as rtl

        row = _audit_row(row_id=9, changes={"event_key": "db", "event_type": "x", "payload": {"a": 1}})
        stream = rtl.AccountingEventStream()
        mocker.patch.object(stream, "_persisted_events", return_value=[stream._row_to_event(row)])
        events = stream.get_recent_events(10)
        assert events[0]["audit_id"] == 9
        assert events[0]["data"]["a"] == 1

    def test_stream_is_bounded(self):
        from services import real_time_listeners as rtl

        stream = rtl.AccountingEventStream()
        original = rtl._STREAM_LIMIT
        rtl._STREAM_LIMIT = 3
        try:
            for index in range(5):
                stream.emit_event("x", {"index": index})
            assert len(stream.events) == 3
        finally:
            rtl._STREAM_LIMIT = original

    def test_visibility_filters_other_tenants(self, mocker):
        from services import real_time_listeners as rtl

        stream = rtl.AccountingEventStream()
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=1)
        stream.emit_event("own", {"tenant_id": 1})
        stream.emit_event("other", {"tenant_id": 2})
        stream.emit_event("system", {})
        mocker.patch.object(stream, "_persisted_events", return_value=[])
        types = {event["type"] for event in stream.get_recent_events(10)}
        assert types == {"own", "system"}

    def test_visibility_failure_is_logged(self, mocker):
        from services import real_time_listeners as rtl

        warning = mocker.patch.object(rtl.logger, "warning")
        stream = rtl.AccountingEventStream()
        mocker.patch("utils.tenanting.get_active_tenant_id", side_effect=RuntimeError("no ctx"))
        stream.emit_event("x", {})
        mocker.patch.object(stream, "_persisted_events", return_value=[])
        assert len(stream.get_recent_events(10)) == 1
        warning.assert_called()

    def test_persisted_read_failure_falls_back_to_memory(self, mocker):
        from services import real_time_listeners as rtl

        warning = mocker.patch.object(rtl.logger, "warning")
        stream = rtl.AccountingEventStream()
        mocker.patch.object(rtl, "apply_tenant_scope", side_effect=RuntimeError("db down"))
        stream.emit_event("x", {})
        assert len(stream.get_recent_events(10)) == 1
        warning.assert_called()


class TestPersistenceAgainstDatabase:
    def test_event_rows_are_tenant_scoped_and_readable_by_endpoint(self, db_session, sample_tenant):
        from models.audit import AuditLog
        from services.real_time_listeners import accounting_event_stream

        # The shared stream accumulates events from earlier unit tests; start
        # from a clean projection so this test asserts only its own row.
        accounting_event_stream.events.clear()
        accounting_event_stream.listeners.clear()
        accounting_event_stream._last_seen_event_id = 0
        key = f"endpoint-key-{uuid4().hex}"

        row = AuditLog(
            tenant_id=sample_tenant.id,
            user_id=None,
            action="realtime_accounting_event",
            table_name="journal_entry_created",
            record_id=42,
            changes={
                "schema": 1,
                # Unique per run so a reused test DB (PYTEST_KEEP_TEST_DB)
                # cannot make stale rows from earlier runs inflate the count.
                "event_key": key,
                "event_type": "journal_entry_created",
                "payload": {"entry_id": 42, "entry_number": "JE-42", "description": " persisted"},
            },
        )
        db_session.add(row)
        db_session.commit()
        events = accounting_event_stream.get_recent_events(100)
        # A reused test DB holds events from earlier runs with the same type;
        # identify this test's row by its unique event key, not by type.
        persisted = [event for event in events if event.get("event_key") == key]
        assert len(persisted) == 1
        assert persisted[0]["tenant_id"] == sample_tenant.id
        assert persisted[0]["user_id"] is None
        assert persisted[0]["type"] == "journal_entry_created"
        assert persisted[0]["data"]["entry_id"] == 42
        assert any(
            event.get("event_key") == key
            for event in accounting_event_stream.get_events_by_type("journal_entry_created")
        )

    def test_after_commit_dispatch_reads_real_rows(self, db_session, sample_tenant, mocker, reset_cursor):
        from models.audit import AuditLog
        from services import real_time_listeners as rtl

        stream = _stream(mocker)
        db_session.add(
            AuditLog(
                tenant_id=sample_tenant.id,
                action="realtime_accounting_event",
                table_name="cheque_updated",
                changes={
                    "event_key": "real-row",
                    "event_type": "cheque_updated",
                    "payload": {"cheque_id": 5, "status": "cleared"},
                },
            )
        )
        db_session.commit()
        rtl._after_commit_dispatch(db_session)
        assert any(event.get("event_key") == "real-row" for event in stream.events)


class TestStaticInvariants:
    def test_no_print_or_session_read_in_flush_handlers(self):

        source = (Path(__file__).resolve().parents[3] / "services" / "real_time_listeners.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(source)
        printed = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"
        ]
        assert printed == [], "listener module must log, never print"
        flush_functions = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
            and (
                node.name.startswith("_on_")
                or node.name
                in {
                    "_journal_entry_created",
                    "_journal_entry_updated",
                    "_journal_line_created",
                    "_account_updated",
                    "_expense_created",
                    "_cheque_updated",
                    "_write_outbox",
                }
            )
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name not in flush_functions:
                continue
            for child in ast.walk(node):
                if not isinstance(child, ast.Call):
                    continue
                parts = []
                current = child.func
                while isinstance(current, ast.Attribute):
                    parts.append(current.attr)
                    current = current.value
                assert parts[:2] != ["session", "query"], f"db.session read in {node.name}"
                assert parts[:2] != ["session", "get"], f"db.session.get in {node.name}"
