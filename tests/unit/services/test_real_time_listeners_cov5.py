"""Cov5: real_time_listeners — no-account, no-approval and unknown-status arcs."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from services import real_time_listeners as rtl


@pytest.fixture(autouse=True)
def _isolate_dispatch_flag(mocker):
    mocker.patch.object(rtl, "_has_pending_durable_events", False)


class Connection:
    def __init__(self):
        self.statements = []

    def execute(self, statement):
        self.statements.append(statement)
        return None

    def payload(self):
        return json.loads(self.statements[0].compile().params["changes"])["payload"]


def test_journal_line_without_account_skips_balance_update():
    connection = Connection()
    line = SimpleNamespace(
        id=1,
        tenant_id=11,
        entry_id=2,
        account_id=None,
        account=None,
        debit=0,
        credit=0,
        description="",
    )
    rtl.RealTimeAccountingListeners._on_journal_line_created(line, connection)
    payload = connection.payload()
    assert payload["account_code"] == "Unknown"
    assert payload["account_name"] == "Unknown"
    assert "balance" not in payload


def test_expense_without_approval_skips_notification():
    connection = Connection()
    expense = SimpleNamespace(
        id=2,
        tenant_id=11,
        created_by=1,
        expense_number="EXP-COV5",
        description_ar="مصروف",
        amount_aed=Decimal("100"),
        category_id=3,
        category=None,
        tax_amount=Decimal("0"),
        customs_amount=Decimal("0"),
        requires_approval=False,
    )
    rtl.RealTimeAccountingListeners._on_expense_created(expense, connection)
    payload = connection.payload()
    assert payload["expense_number"] == "EXP-COV5"
    assert payload["requires_approval"] is False
    assert payload["category"] is None
    assert payload["approval_limit"] is None


def test_journal_entry_updated_neither_posted_nor_reversed():
    connection = Connection()
    entry = SimpleNamespace(
        id=3,
        tenant_id=11,
        created_by=1,
        entry_number="JE-X",
        is_posted=False,
        is_reversed=False,
        updated_at=None,
    )
    rtl.RealTimeAccountingListeners._on_journal_entry_updated(entry, connection)
    payload = connection.payload()
    assert payload["is_posted"] is False
    assert payload["is_reversed"] is False
    assert payload["updated_at"] is None


def test_account_updated_normal_balance_projected_only_after_commit():
    connection = Connection()
    account = SimpleNamespace(
        id=4,
        tenant_id=11,
        code="1100",
        full_name="1100 - Cash",
        updated_at=datetime.now(UTC),
        get_balance=lambda: (_ for _ in ()).throw(AssertionError("in-flush balance read")),
    )
    rtl.RealTimeAccountingListeners._on_account_updated(account, connection)
    payload = connection.payload()
    assert payload["account_code"] == "1100"
    assert payload["needs_balance_projection"] is True


def test_cheque_updated_unknown_status_is_still_durable():
    connection = Connection()
    cheque = SimpleNamespace(
        id=5,
        tenant_id=11,
        user_id=1,
        cheque_bank_number="CHQ-COV5",
        status="pending",
        amount_aed=Decimal("500"),
        cheque_type="incoming",
        updated_at=datetime.now(UTC),
    )
    rtl.RealTimeAccountingListeners._on_cheque_updated(cheque, connection)
    payload = connection.payload()
    assert payload["status"] == "pending"
    assert payload["cheque_number"] == "CHQ-COV5"


def test_unknown_event_type_derives_no_notification():
    rtl.accounting_event_stream.events.clear()
    rtl._derive_notifications("unknown_event", {})
    assert rtl.accounting_event_stream.events == []
