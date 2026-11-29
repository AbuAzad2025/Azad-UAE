from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from extensions import db
from models import GLAccount, GLPeriod
from services.document_sequence_service import DocumentSequenceService
from services.gl_helpers import (
    assert_period_open,
    balance_tolerance,
    get_account,
    next_entry_number,
    resolve_tenant_id,
)


def _mock_tenant_query(mocker, active_count, tenant_id=None):
    mock_tenant = MagicMock()
    mock_tenant.id = tenant_id or 1
    chain = mocker.patch("models.Tenant.query")
    filtered = chain.filter_by.return_value
    filtered.count.return_value = active_count
    filtered.first.return_value = mock_tenant if active_count == 1 else None
    return chain


@pytest.fixture
def gl_account(db_session, sample_tenant):
    acct = GLAccount(
        tenant_id=sample_tenant.id,
        code=f"1{uuid.uuid4().hex[:4]}",
        name="Cash",
        type="asset",
        is_active=True,
    )
    db_session.add(acct)
    db_session.flush()
    return acct


class TestResolveTenantId:
    def test_from_branch_id(self, db_session, sample_branch):
        tid = resolve_tenant_id(branch_id=sample_branch.id)
        assert tid == sample_branch.tenant_id

    def test_from_user_id(self, db_session, sample_user):
        tid = resolve_tenant_id(user_id=sample_user.id)
        assert tid == sample_user.tenant_id

    def test_from_active_tenant_context(self, mocker, sample_tenant):
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=sample_tenant.id)
        assert resolve_tenant_id() == sample_tenant.id

    def test_single_active_tenant_fallback(self, mocker, sample_tenant):
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=None)
        _mock_tenant_query(mocker, 1, sample_tenant.id)
        assert resolve_tenant_id() == sample_tenant.id

    def test_multiple_active_tenants_raises(self, mocker):
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=None)
        _mock_tenant_query(mocker, 2)
        with pytest.raises(ValueError, match="active tenants found"):
            resolve_tenant_id()

    def test_no_active_tenants_raises(self, mocker):
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=None)
        _mock_tenant_query(mocker, 0)
        with pytest.raises(ValueError, match="no active tenants"):
            resolve_tenant_id()

    def test_get_active_tenant_failure_logged(self, mocker, sample_tenant):
        mocker.patch(
            "utils.tenanting.get_active_tenant_id",
            side_effect=RuntimeError("session corrupt"),
        )
        mocker.patch(
            "services.logging_core.LoggingCore.log_error",
            side_effect=RuntimeError("log sink down"),
        )
        _mock_tenant_query(mocker, 1, sample_tenant.id)
        assert resolve_tenant_id() == sample_tenant.id

    def test_database_lookup_failure_raises(self, mocker):
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=None)
        chain = mocker.patch("models.Tenant.query")
        chain.filter_by.return_value.count.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError, match="database lookup failed"):
            resolve_tenant_id()

    def test_unresolved_tenant_raises(self, mocker):
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=None)
        mock_t = MagicMock()
        mock_t.id = None
        chain = mocker.patch("models.Tenant.query")
        filtered = chain.filter_by.return_value
        filtered.count.return_value = 1
        filtered.first.return_value = mock_t
        with pytest.raises(ValueError, match="could not determine tenant_id"):
            resolve_tenant_id()

    def test_strict_mode_never_infers_single_tenant(self, mocker, sample_tenant):
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=None)
        _mock_tenant_query(mocker, 1, sample_tenant.id)
        with pytest.raises(ValueError, match="explicit tenant is required in strict mode"):
            resolve_tenant_id(strict=True)

    def test_invalid_branch_returns_via_user(self, db_session, sample_user):
        tid = resolve_tenant_id(branch_id=999999, user_id=sample_user.id)
        assert tid == sample_user.tenant_id


class TestGetAccount:
    def test_with_tenant_id(self, gl_account, sample_tenant):
        found = get_account(gl_account.code, tenant_id=sample_tenant.id)
        assert found.id == gl_account.id

    def test_without_tenant_legacy_fallback(self, gl_account, mocker):
        mocker.patch("services.gl_helpers.resolve_tenant_id", return_value=gl_account.tenant_id)
        found = get_account(gl_account.code)
        assert found is not None

    def test_missing_account(self, sample_tenant):
        assert get_account("NONEXIST", tenant_id=sample_tenant.id) is None


class TestNextEntryNumber:
    """The counter is a row-locked DocumentSequence, not MAX(entry_number).

    The old MAX+1 scan returned the same number to two writers on an empty
    table (unique violation → 500 → full rollback). These tests pin the
    counter semantics that make that impossible.
    """

    def test_first_entry_of_year(self, db_session, sample_tenant):
        num = next_entry_number(sample_tenant.id, entry_date=datetime(2026, 1, 1, tzinfo=UTC))
        assert num == "JE-2026-0001"

    def test_two_attempts_get_distinct_numbers(self, db_session, sample_tenant):
        # Two allocations must never collide — this is the exact case the old
        # MAX(entry_number)+1 approach got wrong on an empty journal.
        first = next_entry_number(sample_tenant.id, entry_date=datetime(2026, 1, 1, tzinfo=UTC))
        second = next_entry_number(sample_tenant.id, entry_date=datetime(2026, 1, 1, tzinfo=UTC))
        assert first == "JE-2026-0001"
        assert second == "JE-2026-0002"

    def test_increments_from_existing_counter(self, db_session, sample_tenant):
        seq = DocumentSequenceService.get_or_create(sample_tenant.id, "gl_entry", prefix="JE")
        seq.counter = 5
        db_session.flush()
        num = next_entry_number(sample_tenant.id, entry_date=datetime(2026, 6, 15, tzinfo=UTC))
        assert num == "JE-2026-0005"

    def test_counter_is_tenant_scoped(self, db_session, sample_tenant):
        from models import Tenant

        other = Tenant(
            name="Second tenant",
            name_ar="مستأجر ثانٍ",
            slug="gl-entry-second-tenant",
            email="gl-entry-second@example.com",
            country="AE",
            is_active=True,
        )
        db_session.add(other)
        db_session.flush()
        assert next_entry_number(sample_tenant.id, entry_date=datetime(2026, 1, 1, tzinfo=UTC)) == "JE-2026-0001"
        assert next_entry_number(other.id, entry_date=datetime(2026, 1, 1, tzinfo=UTC)) == "JE-2026-0001"

    def test_counter_rolls_back_with_caller_transaction(self, db_session, sample_tenant):
        # A failed posting must not burn the number: the counter increment is
        # flushed inside the caller's boundary, never committed on its own.
        first = next_entry_number(sample_tenant.id, entry_date=datetime(2026, 1, 1, tzinfo=UTC))
        assert first == "JE-2026-0001"
        savepoint = db_session.begin_nested()
        burned = next_entry_number(sample_tenant.id, entry_date=datetime(2026, 1, 1, tzinfo=UTC))
        assert burned == "JE-2026-0002"
        savepoint.rollback()
        again = next_entry_number(sample_tenant.id, entry_date=datetime(2026, 1, 1, tzinfo=UTC))
        assert again == burned

    def test_never_commits(self, db_session, sample_tenant, mocker):
        commit_spy = mocker.patch.object(db.session, "commit")
        next_entry_number(sample_tenant.id, entry_date=datetime(2026, 1, 1, tzinfo=UTC))
        commit_spy.assert_not_called()

    def test_without_tenant_id_uses_active_tenant(self, mocker, sample_tenant):
        mocker.patch("services.gl_helpers.resolve_tenant_id", return_value=sample_tenant.id)
        assert next_entry_number(None, entry_date=datetime(2026, 1, 1, tzinfo=UTC)) == "JE-2026-0001"


class TestBalanceTolerance:
    def test_ledger_quantum_default(self):
        assert balance_tolerance() == Decimal("0.001")
        assert balance_tolerance(None) == Decimal("0.001")
        assert balance_tolerance("UNKNOWN") == Decimal("0.001")

    @pytest.mark.parametrize("currency", ["AED", "ILS", "USD", "EUR"])
    def test_three_decimal_currencies(self, currency):
        assert balance_tolerance(currency) == Decimal("0.001")

    @pytest.mark.parametrize("currency", ["JOD", "BHD", "KWD", "OMR", "QAR"])
    def test_five_decimal_currencies(self, currency):
        assert balance_tolerance(currency) == Decimal("0.00001")

    def test_currency_normalisation(self):
        assert balance_tolerance("  kwd ") == Decimal("0.00001")

    def test_matches_canonical_currency_map(self):
        from utils.balance_tolerance import CURRENCY_BALANCE_TOLERANCE

        for code, expected in CURRENCY_BALANCE_TOLERANCE.items():
            assert balance_tolerance(code) == expected

    def test_reexports_the_canonical_helper(self):
        from services.gl_posting import balance_tolerance as posting_helper
        from utils.balance_tolerance import balance_tolerance as canonical

        assert balance_tolerance is canonical
        assert posting_helper is canonical


class TestAssertPeriodOpen:
    def test_open_period_passes(self, sample_tenant):
        assert_period_open(datetime(2025, 6, 15, tzinfo=UTC), sample_tenant.id)

    def test_none_tenant_skips(self):
        assert_period_open(datetime(2025, 6, 15, tzinfo=UTC), None)

    def test_closed_period_raises(self, db_session, sample_tenant):
        period = GLPeriod(
            tenant_id=sample_tenant.id,
            year=2025,
            month=6,
            is_closed=True,
        )
        db_session.add(period)
        db_session.flush()
        with pytest.raises(ValueError, match="2025-06"):
            assert_period_open(datetime(2025, 6, 15, tzinfo=UTC), sample_tenant.id)
