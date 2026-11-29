"""Real branch tests for ``services/partner_service.py``.

The GL/posting and query boundaries are stubbed; the distribution lifecycle,
segregation-of-duties rule, reversal mirror entries, transaction type gates and
tenant-scoped report helpers are the real code under test.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.gl_account_resolver import GLMappingError
from services.gl_service import GLService
from services.partner_service import PARTNER_DISTRIBUTION_CANCEL_REF, PartnerService, _current_actor


@pytest.fixture
def svc(mocker):
    db = mocker.patch("services.partner_service.db")
    post = mocker.patch("services.gl_posting.post_or_fail")
    mocker.patch.object(GLService, "get_account_code_for_concept", return_value="2150")
    mocker.patch.object(GLService, "get_default_liquidity_account", return_value="1120")
    mocker.patch("utils.tax_settings._resolve_main_branch", return_value=1)
    mocker.patch("utils.currency_utils.get_system_default_currency", return_value="AED")
    return SimpleNamespace(db=db, post=post)


def _partner(**overrides):
    values = {
        "id": 1,
        "tenant_id": 1,
        "is_active": True,
        "scope_type": "company",
        "scope_id": None,
        "share_percentage": Decimal("50"),
        "expense_share_percentage": Decimal("10"),
        "loss_share_percentage": Decimal("50"),
        "fixed_monthly_amount": Decimal("0"),
        "min_profit_threshold": Decimal("0"),
        "current_balance": Decimal("0"),
        "total_profit_received": Decimal("0"),
        "total_loss_borne": Decimal("0"),
        "total_withdrawals": Decimal("0"),
        "total_additional_investment": Decimal("0"),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _dist(**overrides):
    values = {
        "id": 7,
        "tenant_id": 1,
        "partner_id": 1,
        "status": "approved",
        "created_by": 5,
        "net_due": 100.0,
        "period_start": date(2026, 1, 1),
        "period_end": date(2026, 1, 31),
        "notes": "",
        "updated_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _pnl(net=1000.0):
    return {
        "revenue": 10000.0,
        "cogs": 2000.0,
        "expenses": 1000.0,
        "commissions": 50.0,
        "gross_profit": 8000.0,
        "net_profit": net,
    }


class TestActorAndHelpers:
    def test_bind_and_reset_actor(self):
        token = PartnerService.bind_actor(17)
        assert PartnerService.current_actor() == 17
        _current_actor.reset(token)
        assert PartnerService.current_actor() is None

    def test_resolve_concept_account_falls_back_to_tenant_mapping(self, mocker):
        lookup = mocker.patch.object(
            GLService,
            "get_account_code_for_concept",
            side_effect=[
                GLMappingError(
                    tenant_id=1,
                    concept_code="PARTNER_CURRENT_ACCOUNT",
                    branch_id=1,
                    issue="No branch mapping; tenant mapping remains available.",
                ),
                "2150",
            ],
        )
        assert PartnerService._resolve_concept_account("PARTNER_CURRENT_ACCOUNT", 1, 1) == "2150"
        assert lookup.call_count == 2

    def test_payment_metadata_preserves_existing_notes_and_appends_once(self):
        dist = _dist(notes="original note")
        stamp = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
        PartnerService._record_payment_metadata(dist, paid_by=9, paid_at=stamp)
        assert "original note" in dist.notes and "paid_by=9" in dist.notes and "2026-02-01T12:00:00+00:00" in dist.notes
        PartnerService._record_payment_metadata(dist, paid_at=stamp)
        assert dist.notes.count("PAYMENT_AUDIT|") == 1
        assert "paid_by=" not in dist.notes.split("PAYMENT_AUDIT|", 1)[1]

    def test_months_in_period(self):
        assert PartnerService._months_in_period(date(2026, 3, 1), date(2026, 2, 1)) == 1
        assert PartnerService._months_in_period(date(2026, 1, 15), date(2026, 3, 3)) == 3

    def test_active_window_overlap_and_no_overlap(self):
        partner = _partner()
        assert PartnerService._active_window(partner, date(2026, 1, 1), date(2026, 1, 31)) == (
            date(2026, 1, 1),
            date(2026, 1, 31),
        )
        partner.start_date = date(2026, 1, 10)
        partner.end_date = date(2026, 1, 20)
        assert PartnerService._active_window(partner, date(2026, 1, 1), date(2026, 1, 31)) == (
            date(2026, 1, 10),
            date(2026, 1, 20),
        )
        partner.start_date = date(2026, 2, 1)
        partner.end_date = date(2026, 2, 28)
        assert PartnerService._active_window(partner, date(2026, 1, 1), date(2026, 1, 31)) is None

    def test_scope_rank(self):
        assert PartnerService._scope_rank("warehouse") == 0
        assert PartnerService._scope_rank("branch") == 1
        assert PartnerService._scope_rank(None) == 2
        assert PartnerService._scope_rank("unknown") == 2

    def test_return_reduction_skips_nonpositive_and_handles_inclusive_vat(self, mocker):
        rows = [
            (1, 0, None, 1, 10, None, 1, False, 5, 100, 5),
            (2, 2, Decimal("105"), 2, 10, None, 1, True, 5, 100, 5),
            (3, 3, Decimal("50"), 3, 10, None, 1, False, 5, 100, 5),
        ]
        mocker.patch.object(PartnerService, "_approved_return_rows", return_value=rows)
        assert PartnerService._return_revenue_reduction(1, None, None, "warehouse", 9) == Decimal("150.000")
        assert PartnerService._return_revenue_reduction(1, None, None, "company", None) == Decimal("47.500")

    def test_return_cogs_reduction_caps_at_the_sold_quantity(self, mocker):
        rows = [(1, 5, None, 1, 3, Decimal("10"), 1, False, 5, 100, 5)]
        mocker.patch.object(PartnerService, "_approved_return_rows", return_value=rows)
        assert PartnerService._return_cogs_reduction(1, None, None, "company", None) == Decimal("30.000")

    def test_scope_expenses_requires_a_warehouse_id(self):
        with pytest.raises(ValueError):
            PartnerService.get_scope_expenses(1, date(2026, 1, 1), date(2026, 1, 31), "warehouse", None)

    def test_scope_commissions_claw_back_returns(self, svc):
        gross_q = MagicMock()
        gross_q.join.return_value.filter.return_value.scalar.return_value = Decimal("100")
        return_q = MagicMock()
        return_q.join.return_value.join.return_value.join.return_value.join.return_value.filter.return_value.all.return_value = [
            (1, 2, 10, Decimal("20")),
            (2, 0, 10, Decimal("20")),
            (3, 20, 10, Decimal("20")),
        ]
        svc.db.session.query.side_effect = [gross_q, return_q]
        assert PartnerService.get_scope_commissions(1, date(2026, 1, 1), date(2026, 1, 31)) == Decimal("76.000")

    def test_calculate_scope_profit(self, mocker):
        for fn in ("get_scope_revenue", "get_scope_cogs", "get_scope_expenses", "get_scope_commissions"):
            mocker.patch.object(PartnerService, fn, return_value=Decimal("100"))
        pnl = PartnerService.calculate_scope_profit(1, date(2026, 1, 1), date(2026, 1, 31))
        assert pnl["net_profit"] == -200.0


class TestDistributionCreation:
    def _partners(self, mocker, partners):
        model = mocker.patch("models.Partner")
        model.query.filter_by.return_value.all.return_value = partners
        dist_model = mocker.patch("models.PartnerProfitDistribution")
        dist_model.query.filter_by.return_value.first.return_value = None
        dist_model.return_value = MagicMock(id=99)
        return dist_model

    def test_share_total_over_100_is_refused(self, svc, mocker):
        self._partners(
            mocker, [_partner(share_percentage=Decimal("70")), _partner(id=2, share_percentage=Decimal("60"))]
        )
        with pytest.raises(ValueError):
            PartnerService.create_distributions(1, date(2026, 1, 1), date(2026, 1, 31))

    def test_negative_profit_without_loss_share_is_refused(self, svc, mocker):
        self._partners(mocker, [_partner(loss_share_percentage=Decimal("0"))])
        mocker.patch.object(PartnerService, "calculate_scope_profit", return_value=_pnl(-100))
        with pytest.raises(ValueError):
            PartnerService.create_distributions(1, date(2026, 1, 1), date(2026, 1, 31))

    def test_allocates_warehouse_branch_and_company_scopes(self, svc, mocker):
        model = self._partners(
            mocker,
            [
                _partner(id=1, scope_type="warehouse", scope_id=8, share_percentage=Decimal("10")),
                _partner(id=2, scope_type="branch", scope_id=4, share_percentage=Decimal("10")),
                _partner(id=3, scope_type="company", share_percentage=Decimal("10")),
            ],
        )
        mocker.patch.object(PartnerService, "calculate_scope_profit", return_value=_pnl(1000))
        mocker.patch.object(PartnerService, "_warehouse_branch_id", return_value=4)
        ids = PartnerService.create_distributions(1, date(2026, 1, 1), date(2026, 1, 31), created_by=2)
        assert ids == [99, 99, 99]
        assert model.call_count == 3

    def test_fixed_amount_proration_and_threshold(self, svc, mocker):
        partner = _partner(
            fixed_monthly_amount=Decimal("100"),
            min_profit_threshold=Decimal("5000"),
            share_percentage=Decimal("20"),
        )
        dist_model = self._partners(mocker, [partner])
        mocker.patch.object(PartnerService, "calculate_scope_profit", return_value=_pnl(1000))
        PartnerService.create_distributions(1, date(2026, 1, 1), date(2026, 1, 10))
        assert dist_model.call_args.kwargs["net_due"] == Decimal("100.000")

    def test_flush_failure_is_reraised(self, svc, mocker):
        self._partners(mocker, [_partner()])
        mocker.patch.object(PartnerService, "calculate_scope_profit", return_value=_pnl(1000))
        svc.db.session.flush.side_effect = RuntimeError("flush failed")
        with pytest.raises(RuntimeError, match="flush failed"):
            PartnerService.create_distributions(1, date(2026, 1, 1), date(2026, 1, 31))


class TestDistributionLifecycle:
    def _approve_setup(self, svc, mocker, dist, partner=None):
        by_id = {dist.id: dist}
        if partner is not None:
            by_id[partner.id] = partner
        svc.db.session.get.side_effect = lambda _model, ident: by_id.get(ident)
        tx_model = mocker.patch("models.PartnerTransaction")
        amount = float(abs(dist.net_due))
        tx_model.return_value = MagicMock(id=55, amount=amount, amount_base=amount)
        partner_model = mocker.patch("models.Partner")
        partner_model.query.filter_by.return_value.first.return_value = None
        return tx_model

    def test_self_approval_requires_an_owner(self, svc, mocker):
        dist = _dist(status="draft", created_by=5)
        self._approve_setup(svc, mocker, dist)
        non_owner = SimpleNamespace(is_owner=False, role=SimpleNamespace(slug="manager"))
        mocker.patch("services.partner_service.is_global_owner_user", return_value=False)
        svc.db.session.get.side_effect = lambda _model, ident: dist if ident == 7 else non_owner
        assert PartnerService.approve_distribution(7, 5) is False
        partner = _partner()
        svc.db.session.get.side_effect = lambda _model, ident: (
            dist if ident == 7 else (partner if ident == 1 else non_owner)
        )
        assert PartnerService.approve_distribution(7, 5, approver_is_owner=True) is True

    def test_self_approval_with_an_owner_approver_object(self, svc, mocker):
        dist = _dist(status="draft", created_by=5)
        partner = _partner()
        self._approve_setup(svc, mocker, dist, partner)
        mocker.patch("services.partner_service.is_global_owner_user", return_value=True)
        assert PartnerService.approve_distribution(7, 5, approver=SimpleNamespace(id=5)) is True

    def test_zero_net_skips_the_gl_leg(self, svc, mocker):
        dist = _dist(status="draft", net_due=0.0)
        self._approve_setup(svc, mocker, dist)
        assert PartnerService.approve_distribution(7, 9) is True
        svc.post.assert_not_called()

    def test_branch_resolver_failure_is_tolerated(self, svc, mocker):
        dist = _dist(status="draft", net_due=50.0)
        partner = _partner()
        self._approve_setup(svc, mocker, dist, partner)
        mocker.patch.object(PartnerService, "_distribution_branch", side_effect=RuntimeError("no branch"))
        assert PartnerService.approve_distribution(7, 9) is True
        assert svc.post.call_args.kwargs["branch_id"] is None

    def test_negative_net_posts_the_loss_share(self, svc, mocker):
        dist = _dist(status="draft", net_due=-50.0)
        partner = _partner()
        self._approve_setup(svc, mocker, dist, partner)
        mocker.patch.object(PartnerService, "_distribution_branch", return_value=1)
        assert PartnerService.approve_distribution(7, 9) is True
        lines = svc.post.call_args.args[0]
        assert lines[0]["concept_code"] == "PARTNER_CURRENT_ACCOUNT"
        assert lines[0]["debit"] == Decimal("50.000")

    def test_pay_negative_net_and_metadata(self, svc):
        dist = _dist(net_due=-50.0, notes="base")
        svc.db.session.get.side_effect = [dist]
        stamp = datetime(2026, 3, 1, tzinfo=UTC)
        assert PartnerService.pay_distribution(7, paid_by=4, paid_at=stamp) is True
        svc.post.assert_not_called()
        assert "paid_by=4" in dist.notes

    def test_pay_positive_net_settles_partner_and_posts_bank_leg(self, svc, mocker):
        dist = _dist(net_due=100.0)
        partner = _partner(current_balance=Decimal("100"))
        svc.db.session.get.side_effect = [dist, partner]
        tx_model = mocker.patch("models.PartnerTransaction")
        tx_model.return_value = MagicMock(id=56)
        assert PartnerService.pay_distribution(7) is True
        lines = svc.post.call_args.args[0]
        assert lines[0]["concept_code"] == "PARTNER_CURRENT_ACCOUNT" and lines[0]["debit"] == 100
        assert lines[1]["concept_code"] == "BANK" and lines[1]["credit"] == 100
        assert partner.current_balance == Decimal("0")

    def test_pay_wrong_tenant_and_flush_error(self, svc):
        svc.db.session.get.return_value = _dist(tenant_id=2)
        assert PartnerService.pay_distribution(7, tenant_id=1) is False
        svc.db.session.get.return_value = _dist(net_due=0.0)
        svc.db.session.flush.side_effect = RuntimeError("pay failed")
        with pytest.raises(RuntimeError, match="pay failed"):
            PartnerService.pay_distribution(7)


class TestReverseAndCancel:
    def test_reverse_guards(self, svc, mocker):
        svc.db.session.get.return_value = _dist(status="paid")
        assert PartnerService.reverse_distribution(7) is False
        svc.db.session.get.return_value = _dist(tenant_id=2)
        assert PartnerService.reverse_distribution(7, tenant_id=1) is False
        svc.db.session.get.return_value = _dist()
        tx_model = mocker.patch("models.PartnerTransaction")
        tx_model.query.filter_by.return_value.first.return_value = MagicMock(id=4)
        assert PartnerService.reverse_distribution(7) is False

    def _reverse_setup(self, svc, mocker, *, net, original_amount, partner=None):
        dist = _dist(net_due=net)
        svc.db.session.get.side_effect = [dist, partner] if partner is not None else [dist]
        tx_model = mocker.patch("models.PartnerTransaction")
        tx_model.query.filter_by.return_value.first.return_value = None
        original = None
        if original_amount is not None:
            original = MagicMock(amount_base=original_amount)
        tx_model.query.filter.return_value.order_by.return_value.first.return_value = original
        tx_model.return_value = MagicMock(id=80)
        mocker.patch.object(PartnerService, "_distribution_branch", return_value=1)
        return dist, tx_model

    def test_reverse_positive_net(self, svc, mocker):
        partner = _partner(current_balance=Decimal("100"), total_profit_received=Decimal("100"))
        dist, tx_model = self._reverse_setup(svc, mocker, net=100.0, original_amount=Decimal("100"), partner=partner)
        assert PartnerService.reverse_distribution(7, reversed_by=3) is True
        lines = svc.post.call_args.args[0]
        assert svc.post.call_args.kwargs["reference_type"] == PARTNER_DISTRIBUTION_CANCEL_REF
        assert lines[0]["concept_code"] == "PARTNER_CURRENT_ACCOUNT" and lines[0]["debit"] == Decimal("100.000")
        assert lines[1]["concept_code"] == "COMMISSION_EXPENSE" and lines[1]["credit"] == Decimal("100.000")
        assert dist.status == "cancelled" and partner.current_balance == Decimal("0")
        assert tx_model.call_args.kwargs["created_by"] == 3

    def test_reverse_negative_net(self, svc, mocker):
        partner = _partner(current_balance=Decimal("-50"), total_loss_borne=Decimal("50"))
        dist, _ = self._reverse_setup(svc, mocker, net=-50.0, original_amount=Decimal("-50"), partner=partner)
        assert PartnerService.reverse_distribution(7) is True
        lines = svc.post.call_args.args[0]
        assert lines[0]["concept_code"] == "COMMISSION_EXPENSE" and lines[0]["debit"] == Decimal("50.000")
        assert lines[1]["concept_code"] == "PARTNER_CURRENT_ACCOUNT" and lines[1]["credit"] == Decimal("50.000")
        assert partner.total_loss_borne == Decimal("0")

    def test_reverse_zero_net_without_original(self, svc, mocker):
        dist, tx_model = self._reverse_setup(svc, mocker, net=0.0, original_amount=None)
        assert PartnerService.reverse_distribution(7) is True
        svc.post.assert_not_called()
        assert dist.status == "cancelled"

    def test_cancel_draft_and_approved(self, svc, mocker):
        svc.db.session.get.return_value = _dist(status="draft")
        assert PartnerService.cancel_distribution(7, cancelled_by=2) is True
        assert svc.db.session.get.return_value.status == "cancelled"
        svc.db.session.get.return_value = _dist(status="approved")
        reverse = mocker.patch.object(PartnerService, "reverse_distribution", return_value=True)
        assert PartnerService.cancel_distribution(7, cancelled_by=2) is True
        assert reverse.call_args.kwargs["reversed_by"] == 2

    def test_cancel_invalid_status_and_tenant(self, svc):
        svc.db.session.get.return_value = _dist(status="paid")
        assert PartnerService.cancel_distribution(7) is False
        svc.db.session.get.return_value = _dist(status="draft", tenant_id=2)
        assert PartnerService.cancel_distribution(7, tenant_id=1) is False


class TestTransactions:
    def test_invalid_type_and_restricted_type_without_distribution(self, svc):
        assert PartnerService.add_transaction(1, "bogus", Decimal("10")) is None
        svc.db.session.get.return_value = _partner()
        assert PartnerService.add_transaction(1, "profit_share", Decimal("10")) is None

    def test_restricted_type_validates_the_distribution(self, svc):
        partner = _partner()
        svc.db.session.get.side_effect = [partner, None]
        assert PartnerService.add_transaction(1, "profit_share", Decimal("10"), distribution_id=3) is None
        svc.db.session.get.side_effect = [
            partner,
            _dist(partner_id=99, status="approved"),
        ]
        assert PartnerService.add_transaction(1, "profit_share", Decimal("10"), distribution_id=3) is None
        svc.db.session.get.side_effect = [
            partner,
            _dist(partner_id=1, status="draft"),
        ]
        assert PartnerService.add_transaction(1, "profit_share", Decimal("10"), distribution_id=3) is None

    def test_negative_amount_posts_the_mirror_legs(self, svc, mocker):
        partner = _partner()
        svc.db.session.get.return_value = partner
        tx_model = mocker.patch("models.PartnerTransaction")
        tx_model.return_value = MagicMock(id=70)
        assert PartnerService.add_transaction(1, "withdrawal", Decimal("-20"), currency="AED") == 70
        lines = svc.post.call_args.args[0]
        assert lines[0]["concept_code"] == "PARTNER_CURRENT_ACCOUNT" and lines[0]["debit"] == 20.0
        assert lines[1]["concept_code"] == "BANK" and lines[1]["credit"] == 20.0

    def test_deposit_increments_additional_investment(self, svc, mocker):
        partner = _partner()
        svc.db.session.get.return_value = partner
        tx_model = mocker.patch("models.PartnerTransaction")
        tx_model.return_value = MagicMock(id=71)
        PartnerService.add_transaction(1, "deposit", Decimal("30"), currency="AED")
        assert partner.total_additional_investment == Decimal("30.000")

    def test_missing_currency_uses_the_system_default(self, svc, mocker):
        partner = _partner()
        svc.db.session.get.return_value = partner
        tx_model = mocker.patch("models.PartnerTransaction")
        tx_model.return_value = MagicMock(id=72)
        default = mocker.patch("utils.currency_utils.get_system_default_currency", return_value="USD")
        PartnerService.add_transaction(1, "adjustment", Decimal("0"))
        assert default.called
        assert tx_model.call_args.kwargs["currency"] == "USD"


class TestStatementsAndLists:
    def test_activity_with_and_without_tid(self, svc, mocker):
        dist_model = mocker.patch("models.PartnerProfitDistribution")
        tx_model = mocker.patch("models.PartnerTransaction")
        PartnerService.get_partner_activity(1, None)
        dist_model.query.filter_by.assert_called_once_with(partner_id=1)
        tx_model.query.filter_by.assert_called_once_with(partner_id=1)
        PartnerService.get_partner_activity(1, 3)
        assert dist_model.query.filter_by.return_value.filter.called
        assert tx_model.query.filter_by.return_value.filter.called

    def test_statement_backdated_opening_balance_and_non_date(self, svc, mocker):
        partner = _partner(current_balance=Decimal("200"))
        svc.db.session.get.return_value = partner
        old = MagicMock(amount_base=Decimal("30"), transaction_date=date(2025, 12, 1))
        current = MagicMock(amount_base=Decimal("20"), transaction_date="not-a-date")

        class _ComparableCol:
            def __ge__(self, other):
                return MagicMock()

            def __le__(self, other):
                return MagicMock()

            def __eq__(self, other):
                return MagicMock()

        tx_module = MagicMock()
        tx_module.partner_id = _ComparableCol()
        tx_module.transaction_date = _ComparableCol()
        tx_module.id = _ComparableCol()
        tx_module.query.filter.return_value.order_by.return_value.all.return_value = [old, current]
        mocker.patch("models.PartnerTransaction", tx_module)
        stmt = PartnerService.get_partner_statement(1, date(2026, 1, 1), date(2026, 1, 31))
        assert stmt["opening_balance"] == 30.0
        assert stmt["closing_balance"] == 50.0
        assert len(stmt["transactions"]) == 1

    def test_unified_statement_with_linked_customers(self, svc, mocker):
        partner = _partner(current_balance=Decimal("50"))
        svc.db.session.get.return_value = partner
        dist_model = mocker.patch("models.PartnerProfitDistribution")
        dist_model.query.filter_by.return_value.order_by.return_value.all.return_value = [
            _dist(status="approved", net_due=100.0),
            _dist(status="draft", net_due=40.0),
        ]
        customer_model = mocker.patch("models.Customer")
        customer_model.query.filter_by.return_value.all.return_value = [
            SimpleNamespace(id=1, name="C", customer_type="partner"),
            SimpleNamespace(id=2, name="D", customer_type="merchant"),
        ]
        mocker.patch("models.PartnerCommissionEntry")
        commissions_q = MagicMock()
        commissions_q.filter.return_value.scalar.return_value = Decimal("100")
        reversals_q = MagicMock()
        reversals_q.join.return_value.join.return_value.join.return_value.join.return_value.filter.return_value.all.return_value = [
            (1, 0, 10, Decimal("20")),
            (2, 30, 10, Decimal("20")),
        ]
        svc.db.session.query.side_effect = [commissions_q, reversals_q]
        result = PartnerService.get_unified_statement(1)
        assert result["company_total"] == 100.0 and result["draft_total"] == 40.0
        assert result["product_commissions_reversed"] == 20.0
        assert result["combined_total"] == 180.0

    def test_unified_statement_guards(self, svc):
        svc.db.session.get.return_value = None
        assert PartnerService.get_unified_statement(1) == {}
        svc.db.session.get.return_value = SimpleNamespace(id=1, tenant_id=2)
        assert PartnerService.get_unified_statement(1, tenant_id=1) == {}

    def test_list_distributions_default_and_paginated(self, svc, mocker):
        model = mocker.patch("models.PartnerProfitDistribution")
        PartnerService.list_distributions(1)
        assert model.query.filter_by.return_value.order_by.return_value.limit.called
        PartnerService.list_distributions(1, "approved", page=2, per_page=5)
        assert model.query.filter_by.return_value.filter_by.called
        assert model.query.filter_by.return_value.filter_by.return_value.order_by.return_value.offset.called

    def test_count_distributions_with_status(self, svc, mocker):
        model = mocker.patch("models.PartnerProfitDistribution")
        PartnerService.count_distributions(1, "draft")
        assert model.query.filter_by.return_value.filter_by.called

    def test_list_linkable_customers(self, svc, mocker):
        assert PartnerService.list_linkable_customers(None) == []
        model = mocker.patch("models.Customer")
        PartnerService.list_linkable_customers(1)
        assert model.query.filter.called

    def test_list_linked_customers(self, svc, mocker):
        model = mocker.patch("models.Customer")
        PartnerService.list_linked_customers(1, 7)
        assert model.query.filter.return_value.filter.called
        PartnerService.list_linked_customers(1, None)
        assert model.query.filter.called

    def test_link_and_unlink_product_partner(self, svc, mocker):
        svc.db.session.get.side_effect = [None, SimpleNamespace()]
        assert PartnerService.link_product_partner(1, 1) is False
        partner = _partner()
        customer = SimpleNamespace(id=1, tenant_id=2, customer_type="partner")
        svc.db.session.get.side_effect = [partner, customer]
        assert PartnerService.link_product_partner(1, 1, tenant_id=1) is False
        customer.tenant_id = 1
        customer.customer_type = "regular"
        svc.db.session.get.side_effect = [partner, customer]
        assert PartnerService.link_product_partner(1, 1) is False
        customer.customer_type = "partner"
        svc.db.session.get.side_effect = [partner, customer]
        assert PartnerService.link_product_partner(1, 1) is True
        assert customer.partner_id == 1
        svc.db.session.get.side_effect = None
        svc.db.session.get.return_value = None
        assert PartnerService.unlink_product_partner(1, partner_id=1) is False
        svc.db.session.get.return_value = customer
        assert PartnerService.unlink_product_partner(1, partner_id=99) is False
        assert PartnerService.unlink_product_partner(1, partner_id=1) is True
        assert customer.partner_id is None
