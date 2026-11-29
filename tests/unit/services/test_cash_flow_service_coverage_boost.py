"""Real coverage tests for services/cash_flow_service.py.

The existing suite always supplies both a tenant and a branch, so the
"unscoped" and "tenant-only" sides of every aggregation filter stay open.
These tests drive each aggregation through those missing scopes with a
controlled query boundary, and pin the date/tenant reader gates.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.cash_flow_service import CashFlowService

START = date(2026, 6, 1)
END = date(2026, 6, 30)


def _mock_query(*, scalar=Decimal("0"), first=None, all_rows=None):
    q = MagicMock()
    q.filter.return_value = q
    q.filter_by.return_value = q
    q.join.return_value = q
    q.order_by.return_value = q
    q.limit.return_value = q
    q.scalar.return_value = scalar
    q.first.return_value = first
    q.all.return_value = list(all_rows or [])
    return q


def _gl_account_mock(mocker, *, fixed=(), by_code=None):
    gl = mocker.patch("services.cash_flow_service.GLAccount")
    fixed_q = _mock_query(all_rows=list(fixed))
    gl.query.filter.return_value = fixed_q

    def _filter_by(**kwargs):
        return _mock_query(first=(by_code or {}).get(kwargs.get("code")))

    gl.query.filter_by.side_effect = _filter_by
    return gl, fixed_q


class TestPrepareScope:
    def test_string_dates_are_parsed(self):
        start, end, tid = CashFlowService._prepare_scope("2026-06-01", "2026-06-30", 5)
        assert start == START
        assert end == END
        assert tid == 5

    def test_date_objects_pass_through(self):
        # Covers the non-string side of both isinstance gates (26->28, 28->30).
        start, end, tid = CashFlowService._prepare_scope(START, END, 5)
        assert start is START
        assert end is END
        assert tid == 5

    def test_active_tenant_fallback(self, mocker):
        mocker.patch("utils.gl_tenant.active_tenant_id", return_value=9)
        assert CashFlowService._prepare_scope(START, END, None)[2] == 9

    def test_missing_active_tenant_raises(self, mocker):
        mocker.patch("utils.gl_tenant.active_tenant_id", return_value=None)
        with pytest.raises(ValueError, match="active tenant"):
            CashFlowService._prepare_scope(START, END, None)


class TestGenerateCashFlowBranches:
    def _mock_sections(self, mocker):
        mocker.patch.object(
            CashFlowService,
            "_get_operating_activities",
            return_value={"net_cash_from_operating": 10.0},
        )
        mocker.patch.object(
            CashFlowService,
            "_get_investing_activities",
            return_value={"net_cash_from_investing": 2.0},
        )
        mocker.patch.object(
            CashFlowService,
            "_get_financing_activities",
            return_value={"net_cash_from_financing": 3.0},
        )
        mocker.patch.object(CashFlowService, "_get_cash_balance", return_value=Decimal("100"))

    def test_date_objects_without_branch(self, mocker):
        self._mock_sections(mocker)
        _, cash_query = _gl_account_mock(mocker)

        report = CashFlowService.generate_cash_flow(START, END, tenant_id=5)

        assert report["period_start"] is START
        assert report["net_change_in_cash"] == 15.0
        assert report["cash_beginning"] == 100.0
        assert report["cash_ending"] == 115.0
        # No second (branch) filter when branch_id is omitted.
        cash_query.filter.assert_not_called()

    def test_branch_filter_applied_to_cash_accounts(self, mocker):
        self._mock_sections(mocker)
        _, cash_query = _gl_account_mock(mocker)

        report = CashFlowService.generate_cash_flow(START, END, branch_id=3, tenant_id=5)

        assert report["branch_id"] == 3
        cash_query.filter.assert_called_once()


class TestOperatingScopeBranches:
    def test_no_tenant_and_no_branch(self, mocker):
        query = _mock_query(scalar=Decimal("7"))
        session = mocker.patch("services.cash_flow_service.db.session")
        session.query.return_value = query
        mocker.patch("utils.gl_tenant.get_gl_account_by_code", return_value=SimpleNamespace(id=1))

        out = CashFlowService._get_operating_activities(START, END)

        assert out["receipts_from_customers"] == 7.0
        assert out["payments_to_suppliers"] == 7.0
        assert out["payments_for_expenses"] == 7.0
        assert out["payments_for_salaries"] == 7.0
        assert out["net_cash_from_operating"] == -14.0

    def test_tenant_without_branch_reaches_salary_branch(self, mocker):
        query = _mock_query(scalar=Decimal("7"))
        session = mocker.patch("services.cash_flow_service.db.session")
        session.query.return_value = query
        mocker.patch("utils.gl_tenant.get_gl_account_by_code", return_value=SimpleNamespace(id=1))

        out = CashFlowService._get_operating_activities(START, END, tenant_id=5)

        assert out["payments_for_salaries"] == 7.0
        assert len(out["items"]) == 4

    def test_no_salary_account_short_circuits(self, mocker):
        query = _mock_query(scalar=Decimal("7"))
        session = mocker.patch("services.cash_flow_service.db.session")
        session.query.return_value = query
        mocker.patch("utils.gl_tenant.get_gl_account_by_code", return_value=None)

        out = CashFlowService._get_operating_activities(START, END, tenant_id=5, branch_id=3)

        assert out["payments_for_salaries"] == 0.0


class TestInvestingScopeBranches:
    def test_no_tenant_and_no_branch(self, mocker):
        query = _mock_query(scalar=Decimal("7"))
        session = mocker.patch("services.cash_flow_service.db.session")
        session.query.return_value = query
        _gl_account_mock(mocker, fixed=[SimpleNamespace(id=2)])

        out = CashFlowService._get_investing_activities(START, END)

        assert out["purchase_of_fixed_assets"] == 7.0
        assert out["sale_of_fixed_assets"] == 7.0
        assert out["net_cash_from_investing"] == 0.0

    def test_tenant_without_branch(self, mocker):
        query = _mock_query(scalar=Decimal("7"))
        session = mocker.patch("services.cash_flow_service.db.session")
        session.query.return_value = query
        _gl_account_mock(mocker, fixed=[SimpleNamespace(id=2)])

        out = CashFlowService._get_investing_activities(START, END, tenant_id=5)

        assert out["purchase_of_fixed_assets"] == 7.0
        assert len(out["items"]) == 2


class TestFinancingScopeBranches:
    def _accounts(self):
        return {
            "3100": SimpleNamespace(id=3),
            "3300": SimpleNamespace(id=4),
            "2210": SimpleNamespace(id=5),
        }

    def test_no_tenant_and_no_branch(self, mocker):
        query = _mock_query(scalar=Decimal("7"))
        session = mocker.patch("services.cash_flow_service.db.session")
        session.query.return_value = query
        _gl_account_mock(mocker, by_code=self._accounts())

        out = CashFlowService._get_financing_activities(START, END)

        assert out["capital_contributions"] == 7.0
        assert out["owner_withdrawals"] == 7.0
        assert out["loans_received"] == 7.0
        assert out["loan_repayments"] == 7.0
        assert out["net_cash_from_financing"] == 0.0

    def test_tenant_without_branch(self, mocker):
        query = _mock_query(scalar=Decimal("7"))
        session = mocker.patch("services.cash_flow_service.db.session")
        session.query.return_value = query
        _gl_account_mock(mocker, by_code=self._accounts())

        out = CashFlowService._get_financing_activities(START, END, tenant_id=5)

        assert out["capital_contributions"] == 7.0
        assert len(out["items"]) == 4


class TestCashBalanceScopeBranches:
    def test_tenant_without_branch(self, mocker):
        query = _mock_query(scalar=Decimal("7"))
        session = mocker.patch("services.cash_flow_service.db.session")
        session.query.return_value = query

        out = CashFlowService._get_cash_balance([SimpleNamespace(id=6)], END, is_beginning=False, tenant_id=5)

        assert out == Decimal("0")

    def test_unscoped_balance(self, mocker):
        query = _mock_query(scalar=Decimal("7"))
        session = mocker.patch("services.cash_flow_service.db.session")
        session.query.return_value = query

        out = CashFlowService._get_cash_balance([SimpleNamespace(id=6)], END, is_beginning=False)

        assert out == Decimal("0")
