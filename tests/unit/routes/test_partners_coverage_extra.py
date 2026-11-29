"""Coverage for the partners route branches the route slice was still missing.

Scope/date/financial validators are driven directly where a form cannot reach
them, and create/edit/distribute/approve/cancel/reverse/transaction endpoints
are driven through the real Flask test client. Service and DB boundaries are
mocked; every assertion checks status, redirect target, flash-worthy outcome or
the exact arguments handed to the service.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from routes.partners import (
    _bounded_int,
    _may_approve_partner_distribution,
    _parse_date,
    _parse_optional_date,
    _scope_validation_error,
)
from tests.unit.routes.conftest import _chain_query


def _partner_mock(pid=1):
    partner = MagicMock()
    partner.id = pid
    partner.tenant_id = 1
    partner.name = "Test Partner"
    partner.name_en = "Test Partner EN"
    partner.code = "P-1"
    partner.scope_type = "company"
    partner.scope_id = None
    partner.partner_type = "investor"
    partner.start_date = date(2025, 1, 1)
    partner.end_date = None
    partner.phone = None
    partner.email = None
    partner.address = None
    partner.id_number = None
    partner.investment_amount = Decimal("0")
    partner.share_percentage = Decimal("0")
    partner.fixed_monthly_amount = Decimal("0")
    partner.expense_share_percentage = Decimal("0")
    partner.loss_share_percentage = Decimal("0")
    partner.min_profit_threshold = Decimal("0")
    partner.notes = None
    partner.is_active = True
    partner.updated_at = None
    partner.get_balance_summary.return_value = {"balance": Decimal("0")}
    return partner


def _tenant_chain(**terminals):
    q = _chain_query(**terminals)
    partner = terminals.get("first") or _partner_mock()
    q.filter_by.return_value.first_or_404.return_value = partner
    q.filter_by.return_value.first.return_value = terminals.get("first")
    return q


@pytest.fixture
def partners_client(app_factory, bypass_permission_auth):
    with (
        patch("routes.partners.render_template", return_value="ok") as render,
        patch("routes.partners.tenant_query", side_effect=lambda model: _tenant_chain()),
        patch("routes.partners.db.session", MagicMock()) as session,
        patch("routes.partners.PartnerService") as service,
    ):
        from routes.partners import partners_bp

        app = app_factory(partners_bp)
        client = app.test_client()
        client._mocks = {"render": render, "session": session, "service": service}
        yield client


class TestPartnerParsingHelpersCoverage:
    """Lines 66-89: bounded ints, default dates and strict optional dates."""

    def test_parse_date_default_is_today(self):
        parsed = _parse_date(None)
        assert isinstance(parsed, date)

    def test_parse_date_from_string(self):
        assert _parse_date("2025-06-30") == date(2025, 6, 30)

    def test_bounded_int_malformed_value_uses_default(self):
        assert _bounded_int("abc", default=5) == 5
        assert _bounded_int(object(), default=5) == 5

    def test_bounded_int_clamps(self):
        assert _bounded_int("-2") == 1
        assert _bounded_int("99999999") == 1000000
        assert _bounded_int("") is None

    def test_optional_date_blank_is_none(self):
        assert _parse_optional_date("") is None
        assert _parse_optional_date(None) is None

    def test_optional_date_valid(self):
        assert _parse_optional_date("2025-03-04") == date(2025, 3, 4)

    @pytest.mark.parametrize("raw", ["yesterday", "2025-13-40", 12345])
    def test_optional_date_invalid_raises(self, raw):
        with pytest.raises(ValueError):
            _parse_optional_date(raw)


class TestScopeValidationCoverage:
    """Lines 92-120: the scope/type allow-list and tenant ownership checks."""

    def test_invalid_scope_type_is_rejected(self):
        msg = _scope_validation_error(1, "planet", None, "investor")
        assert "مستوى الشراكة" in msg

    def test_invalid_partner_type_is_rejected(self):
        msg = _scope_validation_error(1, "company", None, "alien")
        assert "نوع الشريك" in msg

    def test_company_scope_needs_no_id(self):
        assert _scope_validation_error(1, "company", None, "investor") is None

    def test_branch_scope_without_tenant_is_rejected(self):
        msg = _scope_validation_error(None, "branch", 2, "branch_partner")
        assert "الفرع أو المستودع" in msg

    def test_branch_scope_without_id_is_rejected(self):
        msg = _scope_validation_error(1, "branch", None, "branch_partner")
        assert "الفرع أو المستودع" in msg

    def test_branch_scope_with_a_visible_row_is_allowed(self):
        row = SimpleNamespace(tenant_id=1)
        with patch("routes.partners.tenant_query", return_value=_tenant_chain(first=row)):
            assert _scope_validation_error(1, "branch", 2, "branch_partner") is None

    def test_row_hidden_from_scoped_query_is_rechecked_by_id(self):
        """Line 106->110: the identity-map fallback must also honour tenant id."""
        row = SimpleNamespace(tenant_id=1)
        with (
            patch("routes.partners.tenant_query", return_value=_tenant_chain(first=None)),
            patch("routes.partners.db.session.get", return_value=row) as get,
        ):
            assert _scope_validation_error(1, "warehouse", 8, "warehouse_partner") is None
        get.assert_called_once()

    def test_missing_row_is_rejected(self):
        with (
            patch("routes.partners.tenant_query", return_value=_tenant_chain(first=None)),
            patch("routes.partners.db.session.get", return_value=None),
        ):
            msg = _scope_validation_error(1, "branch", 8, "branch_partner")
        assert "لا ينتمي" in msg

    def test_foreign_tenant_row_is_rejected(self):
        row = SimpleNamespace(tenant_id=999)
        with patch("routes.partners.tenant_query", return_value=_tenant_chain(first=row)):
            msg = _scope_validation_error(1, "branch", 8, "branch_partner")
        assert "لا ينتمي" in msg

    def test_approver_authority_needs_owner_or_permission(self, bypass_permission_auth):
        user = bypass_permission_auth
        with patch("routes.partners.is_global_owner_user", return_value=False):
            user.has_permission.side_effect = lambda code: code == "manage_payments"
            assert _may_approve_partner_distribution() is False
            user.has_permission.side_effect = lambda code: code in ("manage_payments", "manage_approvals")
            assert _may_approve_partner_distribution() is True
        with patch("routes.partners.is_global_owner_user", return_value=True):
            assert _may_approve_partner_distribution() is True


class TestIndexCreateEditValidationCoverage:
    """The rerender-on-validation-failure branches of index/create/edit."""

    def test_index_search_filters_render(self, partners_client):
        resp = partners_client.get("/partners/?search=acme")
        assert resp.status_code == 200
        assert "partners/index.html" in partners_client._mocks["render"].call_args[0][0]

    def test_create_invalid_scope_rerenders(self, partners_client):
        resp = partners_client.post(
            "/partners/create",
            data={"name": "Bad scope", "scope_type": "planet", "share_percentage": "10"},
        )
        assert resp.status_code == 200
        partners_client._mocks["session"].add.assert_not_called()

    def test_create_invalid_partner_type_rerenders(self, partners_client):
        resp = partners_client.post(
            "/partners/create",
            data={"name": "Bad type", "partner_type": "alien", "share_percentage": "10"},
        )
        assert resp.status_code == 200
        partners_client._mocks["session"].add.assert_not_called()

    def test_create_invalid_start_date_rerenders(self, partners_client):
        with patch("routes.partners.Partner") as partner_cls:
            partner_cls.query.filter_by.return_value.all.return_value = []
            resp = partners_client.post(
                "/partners/create",
                data={"name": "Bad date", "start_date": "yesterday", "share_percentage": "10"},
            )
        assert resp.status_code == 200
        partners_client._mocks["session"].add.assert_not_called()

    def test_create_invalid_end_date_rerenders(self, partners_client):
        with patch("routes.partners.Partner") as partner_cls:
            partner_cls.query.filter_by.return_value.all.return_value = []
            resp = partners_client.post(
                "/partners/create",
                data={"name": "Bad end", "end_date": "never", "share_percentage": "10"},
            )
        assert resp.status_code == 200
        partners_client._mocks["session"].add.assert_not_called()

    def test_create_end_before_start_rerenders(self, partners_client):
        resp = partners_client.post(
            "/partners/create",
            data={
                "name": "Backwards",
                "start_date": "2025-06-30",
                "end_date": "2025-01-01",
                "share_percentage": "10",
            },
        )
        assert resp.status_code == 200
        partners_client._mocks["session"].add.assert_not_called()

    def test_edit_without_scope_fields_keeps_existing_scope(self, partners_client):
        partner = _partner_mock(2)
        partner.scope_type = "company"
        partner.partner_type = "investor"
        with patch("routes.partners.tenant_query", return_value=_tenant_chain(first=partner)):
            resp = partners_client.post(
                "/partners/2/edit",
                data={"name": "Keeps scope", "share_percentage": "10"},
            )
        assert resp.status_code in (302, 303)
        assert partner.scope_type == "company"
        assert partner.partner_type == "investor"

    def test_edit_invalid_scope_rerenders(self, partners_client):
        partner = _partner_mock(2)
        with patch("routes.partners.tenant_query", return_value=_tenant_chain(first=partner)):
            resp = partners_client.post(
                "/partners/2/edit",
                data={"name": "Bad scope", "scope_type": "planet"},
            )
        assert resp.status_code == 200
        assert "partners/edit.html" in partners_client._mocks["render"].call_args[0][0]

    def test_edit_invalid_date_rerenders(self, partners_client):
        partner = _partner_mock(2)
        with (
            patch("routes.partners.tenant_query", return_value=_tenant_chain(first=partner)),
            patch("routes.partners.Partner") as partner_cls,
        ):
            partner_cls.query.filter_by.return_value.all.return_value = []
            partner_cls.query.filter.return_value.all.return_value = []
            resp = partners_client.post(
                "/partners/2/edit",
                data={"name": "Bad date", "start_date": "yesterday"},
            )
        assert resp.status_code == 200

    def test_edit_end_before_start_rerenders(self, partners_client):
        partner = _partner_mock(2)
        with patch("routes.partners.tenant_query", return_value=_tenant_chain(first=partner)):
            resp = partners_client.post(
                "/partners/2/edit",
                data={
                    "name": "Backwards",
                    "start_date": "2025-06-30",
                    "end_date": "2025-01-01",
                },
            )
        assert resp.status_code == 200


class TestDistributionLifecycleCoverage:
    """Pagination, self-approval, owner approval and the cancel/reverse legs."""

    def test_distributions_with_page_paginates(self, partners_client):
        svc = partners_client._mocks["service"]
        svc.list_distributions.return_value = []
        svc.count_distributions.return_value = 45
        resp = partners_client.get("/partners/distributions?status=draft&page=2&per_page=10")
        assert resp.status_code == 200
        svc.list_distributions.assert_called_once_with(1, status="draft", page=2, per_page=10)
        svc.count_distributions.assert_called_once_with(1, "draft")
        pagination = partners_client._mocks["render"].call_args[1]["pagination"]
        assert pagination["total"] == 45
        assert pagination["pages"] == 5

    def test_distribute_without_dates_flashes_and_rerenders(self, partners_client):
        resp = partners_client.post("/partners/distribute", data={"period_end": "2025-05-31"})
        assert resp.status_code == 200
        partners_client._mocks["service"].create_distributions.assert_not_called()

    def test_approve_rejects_the_creator(self, partners_client):
        dist = SimpleNamespace(id=7, created_by=42)
        svc = partners_client._mocks["service"]
        with (
            patch("routes.partners.tenant_query", return_value=_tenant_chain(first=dist)),
            patch("routes.partners.is_global_owner_user", return_value=False),
        ):
            resp = partners_client.post("/partners/distributions/7/approve", follow_redirects=False)
        assert resp.status_code in (302, 303)
        svc.approve_distribution.assert_not_called()

    def test_owner_approval_passes_approver(self, partners_client):
        svc = partners_client._mocks["service"]
        svc.approve_distribution.return_value = True
        with patch("routes.partners.is_global_owner_user", return_value=True):
            resp = partners_client.post("/partners/distributions/7/approve", follow_redirects=False)
        assert resp.status_code in (302, 303)
        kwargs = svc.approve_distribution.call_args[1]
        assert kwargs["tenant_id"] == 1
        assert "approver" in kwargs

    def test_approve_exception_flashes_generic_error(self, partners_client):
        svc = partners_client._mocks["service"]
        svc.approve_distribution.side_effect = RuntimeError("approver down")
        with patch("routes.partners.is_global_owner_user", return_value=True):
            resp = partners_client.post("/partners/distributions/7/approve", follow_redirects=False)
        assert resp.status_code in (302, 303)

    def test_pay_exception_flashes_generic_error(self, partners_client):
        svc = partners_client._mocks["service"]
        svc.pay_distribution.side_effect = RuntimeError("pay down")
        resp = partners_client.post("/partners/distributions/9/pay", follow_redirects=False)
        assert resp.status_code in (302, 303)

    @pytest.mark.parametrize("result", [True, False])
    def test_cancel_distribution_outcomes(self, partners_client, result):
        svc = partners_client._mocks["service"]
        svc.cancel_distribution.return_value = result
        resp = partners_client.post("/partners/distributions/9/cancel", follow_redirects=False)
        assert resp.status_code in (302, 303)
        kwargs = svc.cancel_distribution.call_args[1]
        assert kwargs["tenant_id"] == 1
        assert kwargs["cancelled_by"] == 42

    def test_cancel_distribution_exception(self, partners_client):
        svc = partners_client._mocks["service"]
        svc.cancel_distribution.side_effect = RuntimeError("cancel down")
        resp = partners_client.post("/partners/distributions/9/cancel", follow_redirects=False)
        assert resp.status_code in (302, 303)

    @pytest.mark.parametrize("result", [True, False])
    def test_reverse_distribution_outcomes(self, partners_client, result):
        svc = partners_client._mocks["service"]
        svc.reverse_distribution.return_value = result
        resp = partners_client.post("/partners/distributions/9/reverse", follow_redirects=False)
        assert resp.status_code in (302, 303)
        kwargs = svc.reverse_distribution.call_args[1]
        assert kwargs["tenant_id"] == 1
        assert kwargs["reversed_by"] == 42

    def test_reverse_distribution_exception(self, partners_client):
        svc = partners_client._mocks["service"]
        svc.reverse_distribution.side_effect = RuntimeError("reverse down")
        resp = partners_client.post("/partners/distributions/9/reverse", follow_redirects=False)
        assert resp.status_code in (302, 303)


class TestManualTransactionCoverage:
    """Lines 585-603: the approval-gated profit-share transaction type."""

    def test_profit_share_requires_approval_authority(self, partners_client, mock_user):
        mock_user.has_permission.side_effect = lambda code: code == "manage_payments"
        with patch("routes.partners.is_global_owner_user", return_value=False):
            resp = partners_client.post(
                "/partners/3/tx",
                data={"transaction_type": "profit_share", "amount": "50"},
                follow_redirects=False,
            )
        assert resp.status_code in (302, 303)
        partners_client._mocks["service"].add_transaction.assert_not_called()

    def test_profit_share_without_distribution_id_is_rejected(self, partners_client):
        resp = partners_client.post(
            "/partners/3/tx",
            data={"transaction_type": "profit_share", "amount": "50"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        partners_client._mocks["service"].add_transaction.assert_not_called()

    def test_profit_share_needs_an_approved_distribution(self, partners_client):
        with patch("routes.partners.tenant_query", return_value=_tenant_chain(first=None)):
            resp = partners_client.post(
                "/partners/3/tx",
                data={"transaction_type": "profit_share", "amount": "50", "distribution_id": "7"},
                follow_redirects=False,
            )
        assert resp.status_code in (302, 303)
        partners_client._mocks["service"].add_transaction.assert_not_called()

    def test_profit_share_against_approved_distribution(self, partners_client):
        dist = SimpleNamespace(id=7, status="approved")
        svc = partners_client._mocks["service"]
        svc.add_transaction.return_value = 55
        with patch("routes.partners.tenant_query", return_value=_tenant_chain(first=dist)):
            resp = partners_client.post(
                "/partners/3/tx",
                data={"transaction_type": "profit_share", "amount": "50", "distribution_id": "7"},
                follow_redirects=False,
            )
        assert resp.status_code in (302, 303)
        kwargs = svc.add_transaction.call_args[1]
        assert kwargs["distribution_id"] == 7
        assert kwargs["amount"] == Decimal("50")

    def test_unknown_transaction_type_is_rejected(self, partners_client):
        resp = partners_client.post(
            "/partners/3/tx",
            data={"transaction_type": "magic", "amount": "10"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        partners_client._mocks["service"].add_transaction.assert_not_called()


class TestPreviewPnlCoverage:
    """Lines 639-643: hostile scope falls back to company with no scope id."""

    def test_invalid_scope_falls_back_to_company(self, partners_client):
        svc = partners_client._mocks["service"]
        svc.calculate_scope_profit.return_value = {"net_profit": 0}
        resp = partners_client.get(
            "/partners/api/preview-pnl",
            query_string={"scope_type": "planet", "scope_id": "2"},
        )
        assert resp.status_code == 200
        args = svc.calculate_scope_profit.call_args[0]
        assert args[3] == "company"
        assert args[4] is None

    def test_explicit_company_scope_has_no_scope_id(self, partners_client):
        svc = partners_client._mocks["service"]
        svc.calculate_scope_profit.return_value = {"net_profit": 0}
        resp = partners_client.get(
            "/partners/api/preview-pnl",
            query_string={"scope_type": "company", "scope_id": "2"},
        )
        assert resp.status_code == 200
        assert svc.calculate_scope_profit.call_args[0][4] is None


class TestPartnersPermissionCoverage:
    """The mutation endpoints refuse callers without the mapped permission."""

    @pytest.mark.parametrize(
        ("path", "denied"),
        [
            ("/partners/create", "manage_users"),
            ("/partners/distributions/9/cancel", "manage_payments"),
            ("/partners/distributions/9/reverse", "manage_payments"),
            ("/partners/distributions/7/approve", "manage_approvals"),
        ],
    )
    def test_mutation_denied(self, partners_client, mock_user, path, denied):
        mock_user.has_permission.side_effect = lambda code: code != denied
        with (
            patch("utils.decorators.is_global_owner_user", return_value=False),
            patch("utils.auth_helpers.is_global_owner_user", return_value=False),
        ):
            resp = partners_client.post(path, follow_redirects=False)
        assert resp.status_code == 403
