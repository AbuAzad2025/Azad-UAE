"""Real coverage tests for services/fx_revaluation_service.py.

Targets the period/rate guards, the single savepoint, the per-voucher AR/AP
posting paths and the settlement reversals.  DB and rate-provider boundaries
are mocked; the service functions themselves are executed.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

MODULE = "services.fx_revaluation_service"


def _q(all_result=()):
    q = MagicMock()
    q.filter.return_value = q
    q.all.return_value = list(all_result)
    return q


def _sale(**kw):
    defaults = {
        "id": 11,
        "sale_number": "S-11",
        "currency": "USD",
        "exchange_rate": Decimal("3.5"),
        "balance_due": Decimal("350"),
        "branch_id": 2,
        "tenant_id": 1,
        "customer": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def _purchase(**kw):
    defaults = {
        "id": 21,
        "purchase_number": "P-21",
        "currency": "USD",
        "exchange_rate": Decimal("3.5"),
        "amount_aed": Decimal("350"),
        "branch_id": 3,
        "tenant_id": 1,
        "get_paid_amount": MagicMock(return_value=Decimal("0")),
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


class TestPeriodHelpers:
    def test_normalize_period_defaults_and_validates(self):
        from services.fx_revaluation_service import _normalize_period

        assert _normalize_period(None) == datetime.now(UTC).strftime("%Y-%m")
        assert _normalize_period("  ") == datetime.now(UTC).strftime("%Y-%m")
        assert _normalize_period(" 2026-07 ") == "2026-07"
        with pytest.raises(ValueError, match="must be YYYY-MM"):
            _normalize_period("2026/07")
        with pytest.raises(ValueError, match="invalid month"):
            _normalize_period("2026-13")

    @pytest.mark.parametrize(
        ("period", "expected"),
        [("2026-02", "2026-02-28"), ("2024-02", "2024-02-29"), ("2026-12", "2026-12-31")],
    )
    def test_period_end_date(self, period, expected):
        from services.fx_revaluation_service import _period_end_date

        assert _period_end_date(period) == expected

    def test_period_is_closed_true_and_false_and_error(self):
        from services import fx_revaluation_service as fx

        q = _q([MagicMock()])
        with patch("models.gl.GLPeriod") as period_cls, patch.object(fx, "tenant_query", return_value=q):
            period_cls.query.filter_by.return_value.filter.return_value.first.return_value = MagicMock()
            assert fx._period_is_closed("2026-09", 5) is True

        with patch("models.gl.GLPeriod") as period_cls:
            period_cls.query.filter_by.return_value.first.return_value = None
            assert fx._period_is_closed("2026-09", None) is False

        with patch.object(fx, "tenant_query", side_effect=RuntimeError("no db"), create=True):
            assert fx._period_is_closed("2026-09", 3) is False


class TestRateResolution:
    def test_resolve_rate_closed_period_no_stored_rate(self):
        from services.fx_revaluation_service import _resolve_rate

        with (
            patch(f"{MODULE}._period_is_closed", return_value=True),
            patch(f"{MODULE}.ExchangeRateService._get_admin_rate", return_value=None),
        ):
            rate, error = _resolve_rate("USD", "AED", 1, "2026-09")
        assert rate is None
        assert "closed period 2026-09" in error
        assert "live rates are not used" in error

    def test_resolve_rate_closed_period_non_admin_source_refused(self):
        from services.fx_revaluation_service import _resolve_rate

        with (
            patch(f"{MODULE}._period_is_closed", return_value=True),
            patch(f"{MODULE}.ExchangeRateService._get_admin_rate", return_value=MagicMock()),
            patch(
                f"{MODULE}.ExchangeRateService.resolve_exchange_rate_for_transaction",
                return_value={"source": "live_provider", "rate": "3.6"},
            ),
        ):
            rate, error = _resolve_rate("USD", "AED", 1, "2026-09")
        assert rate is None
        assert "Only a stored period-end rate" in error
        assert "live_provider" in error

    def test_resolve_rate_stale_and_missing(self):
        from services.fx_revaluation_service import _resolve_rate

        with (
            patch(f"{MODULE}._period_is_closed", return_value=False),
            patch(
                f"{MODULE}.ExchangeRateService.resolve_exchange_rate_for_transaction",
                return_value={"source": "admin_manual", "rate": "3.6", "stale": True},
            ),
        ):
            rate, error = _resolve_rate("USD", "AED", 1, "2026-09")
        assert rate is None and "Stale exchange rate" in error

        with (
            patch(f"{MODULE}._period_is_closed", return_value=False),
            patch(
                f"{MODULE}.ExchangeRateService.resolve_exchange_rate_for_transaction",
                return_value={"source": "admin_manual", "rate": None},
            ),
        ):
            rate, error = _resolve_rate("USD", "AED", 1, "2026-09")
        assert rate is None and "No exchange rate" in error

    def test_resolve_rate_happy_path_and_context_helpers(self):
        from services import fx_revaluation_service as fx

        with (
            patch.object(fx, "_period_is_closed", return_value=False),
            patch.object(
                fx.ExchangeRateService,
                "resolve_exchange_rate_for_transaction",
                return_value={"source": "admin_manual", "rate": "3.67"},
            ),
        ):
            rate, error = fx._resolve_rate("USD", "AED", None, "2026-09")
            assert rate == Decimal("3.67") and error is None
            assert fx._current_rate("USD", "AED", None) == Decimal("3.67")
            assert (
                fx._rate_error("USD", "AED", None, period_month="2026-09")
                == "No exchange rate for USD -> AED at 2026-09-30."
            )

        token = fx._ACTIVE_PERIOD.set("2024-02")
        try:
            with (
                patch.object(fx, "_period_is_closed", return_value=False),
                patch.object(
                    fx.ExchangeRateService,
                    "resolve_exchange_rate_for_transaction",
                    return_value={"source": "admin_manual", "rate": "3.75"},
                ),
            ):
                assert fx._current_rate("USD", "AED", None) == Decimal("3.75")
        finally:
            fx._ACTIVE_PERIOD.reset(token)

    def test_live_revaluation_periods_scans_entry_notes(self):
        from services import fx_revaluation_service as fx

        old = MagicMock(notes="FX_REVALUATION|2026-08|sale:1")
        recent = MagicMock(notes="FX_REVALUATION|2026-10|purchase:2")
        q = _q([old, recent])
        with patch("models.gl.GLJournalEntry") as entry_cls, patch.object(fx, "tenant_query", return_value=q):
            entry_cls.query = q
            assert fx._live_revaluation_periods("2026-09", 1) == ["2026-08"]
        assert q.filter.call_count == 2
        assert q.all.called

        q2 = _q([old])
        with patch("models.gl.GLJournalEntry") as entry_cls, patch.object(fx, "tenant_query", return_value=q2):
            entry_cls.query = q2
            assert fx._live_revaluation_periods("2026-09", None) == ["2026-08"]
        assert q2.filter.call_count == 1

    def test_live_revaluation_periods_query_failure_is_non_blocking(self):
        from services import fx_revaluation_service as fx

        q = _q([])
        q.all.side_effect = RuntimeError("db down")
        with patch("models.gl.GLJournalEntry") as entry_cls, patch.object(fx, "tenant_query", return_value=q):
            entry_cls.query = q
            assert fx._live_revaluation_periods("2026-09", 1) == []

    def test_savepoint_is_nested_transaction_only(self):
        from services import fx_revaluation_service as fx

        nested = MagicMock()
        with patch.object(fx.db.session, "begin_nested", return_value=nested):
            with fx.fx_savepoint("unit"):
                pass
        nested.__enter__.assert_called_once_with()
        nested.__exit__.assert_called_once()


class TestRevaluationCoordinator:
    def test_tenant_resolution_branches(self):
        from services import fx_revaluation_service as fx

        summary = {"skipped_existing_period": True}
        with (
            patch.object(fx, "is_platform_owner", return_value=True),
            patch.object(fx, "_revaluate_for_period", return_value=summary) as run,
        ):
            assert fx.revaluate_open_items(None, "2026-09") is summary
            assert run.call_args.args == (None, "2026-09")

        with (
            patch.object(fx, "is_platform_owner", return_value=False),
            patch.object(fx, "get_active_tenant_id", return_value=17),
            patch.object(fx, "_revaluate_for_period", return_value=summary) as run,
        ):
            fx.revaluate_open_items(None, "2026-09")
            assert run.call_args.args == (17, "2026-09")

        with (
            patch.object(fx, "is_platform_owner", return_value=False),
            patch.object(fx, "get_active_tenant_id", return_value=None),
        ):
            with pytest.raises(ValueError, match="tenant_id is required"):
                fx.revaluate_open_items(None, "2026-09")

    def test_existing_period_is_skipped_without_savepoint(self):
        from services import fx_revaluation_service as fx

        with (
            patch.object(fx, "resolve_tenant_base_currency", return_value="AED"),
            patch.object(fx, "_posted_period_entries", return_value=[4, 5]),
            patch.object(fx, "fx_savepoint") as savepoint,
        ):
            result = fx._revaluate_for_period(1, "2026-09")
        assert result["skipped_existing_period"] is True
        assert result["entry_ids"] == [4, 5]
        savepoint.assert_not_called()

    def test_no_open_items_short_circuits_inside_savepoint(self):
        from services import fx_revaluation_service as fx

        with (
            patch.object(fx, "resolve_tenant_base_currency", return_value="AED"),
            patch.object(fx, "_posted_period_entries", return_value=[]),
            patch.object(fx, "fx_savepoint"),
            patch.object(fx, "_live_revaluation_periods", return_value=[]),
            patch.object(fx, "_open_sales", return_value=[]),
            patch.object(fx, "_open_purchases", return_value=[]),
        ):
            result = fx._revaluate_for_period(1, "2026-09")
        assert result["ar_count"] == 0 and result["ap_count"] == 0
        assert result["entry_ids"] == []

    def test_unwinds_prior_periods_and_posts_both_ledgers(self):
        from services import fx_revaluation_service as fx

        sale, purchase = _sale(), _purchase()
        entry = MagicMock(id=99)
        with (
            patch.object(fx, "resolve_tenant_base_currency", return_value="AED"),
            patch.object(fx, "_posted_period_entries", return_value=[]),
            patch.object(fx, "fx_savepoint"),
            patch.object(fx, "_live_revaluation_periods", return_value=["2026-08", "2026-07"]),
            patch.object(fx, "reverse_previous_revaluation", side_effect=[[1], []]) as reverse,
            patch.object(fx, "_open_sales", return_value=[sale]),
            patch.object(fx, "_open_purchases", return_value=[(purchase, Decimal("350"))]),
            patch.object(fx, "GLService") as gl,
            patch.object(fx, "_post_ar_revaluation") as post_ar,
            patch.object(fx, "_post_ap_revaluation") as post_ap,
        ):
            gl.get_account_code_for_concept.side_effect = lambda code, **kw: code
            result = fx._revaluate_for_period(1, "2026-09")

        assert result["reversed_periods"] == ["2026-08"]
        assert reverse.call_count == 2
        post_ar.assert_called_once()
        post_ap.assert_called_once()
        assert post_ar.call_args.args[0] == [sale]
        assert post_ap.call_args.args[0] == [(purchase, Decimal("350"))]
        assert entry.id == 99


class TestPostingLegs:
    def test_ar_fx_lines_gain_and_loss(self):
        from services.fx_revaluation_service import _ar_fx_lines

        gain = _ar_fx_lines("1130", "AR", "6100", "7100", Decimal("5"), "desc")
        assert gain[0]["debit"] == Decimal("5") and gain[1]["credit"] == Decimal("5")
        loss = _ar_fx_lines("1130", "AR", "6100", "7100", Decimal("-5"), "desc")
        assert loss[0]["account"] == "7100" and loss[0]["debit"] == Decimal("5")
        assert loss[1]["credit"] == Decimal("5")

    def test_sale_receivable_uses_customer_and_branch(self):
        from services import fx_revaluation_service as fx

        customer = MagicMock()
        sale = _sale(customer=customer)
        with (
            patch.object(fx.GLService, "get_customer_credit_account", return_value="1134") as acc,
            patch.object(fx.GLService, "get_customer_credit_concept", return_value="AR_PARTNER") as concept,
        ):
            assert fx._sale_receivable(sale, 7) == ("1134", "AR_PARTNER")
        acc.assert_called_once_with(customer, branch_id=2, tenant_id=7)
        concept.assert_called_once_with(customer)

    def _post_ar(self, sale, *, rate=Decimal("3.6"), concept_map=None):
        from services import fx_revaluation_service as fx

        summary = {"ar_count": 0, "ar_diff": Decimal("0"), "entry_ids": [], "errors": []}
        entry = MagicMock(id=77)
        concepts = concept_map or {"AR": "1130", "FX_GAIN": "6100", "FX_LOSS": "7100"}
        with (
            patch.object(fx, "_current_rate", return_value=rate),
            patch.object(fx, "_rate_error", return_value="rate missing"),
            patch.object(fx, "_sale_receivable", return_value=("1130", "AR")),
            patch.object(fx, "post_or_fail", return_value=entry) as post,
            patch.object(
                fx,
                "convert_and_quantize_aed",
                side_effect=lambda doc, cur, r, **kw: (Decimal(str(doc)) * r).quantize(Decimal("0.001")),
            ),
            patch.object(fx.db.session, "flush"),
        ):
            fx._post_ar_revaluation(
                [sale],
                "AED",
                1,
                datetime(2026, 9, 30, tzinfo=UTC),
                concepts["AR"],
                concepts["FX_GAIN"],
                concepts["FX_LOSS"],
                summary,
            )
        return summary, post

    def test_ar_missing_rate_records_error(self):
        summary, post = self._post_ar(_sale(), rate=None)
        assert summary["errors"] == ["rate missing Skipped Sale #S-11."]
        post.assert_not_called()

    def test_ar_same_or_invalid_rate_and_tiny_balance_are_skipped(self):
        # Same rate -> skipped; tiny open balance -> skipped.
        summary, post = self._post_ar(_sale(), rate=Decimal("3.5"))
        assert summary["ar_count"] == 0 and post.call_count == 0

        summary, post = self._post_ar(_sale(balance_due=Decimal("0.001")), rate=Decimal("3.6"))
        assert summary["ar_count"] == 0 and post.call_count == 0

        # Invalid recorded original rate is rejected, not silently treated as 1.
        with pytest.raises(ValueError, match="original exchange rate"):
            self._post_ar(_sale(exchange_rate=Decimal("0"), balance_due=Decimal("0.001")), rate=Decimal("3.6"))

    def test_ar_gain_posting_tags_notes_and_branch(self):
        summary, post = self._post_ar(_sale())
        assert summary["ar_count"] == 1
        assert summary["ar_diff"] > 0
        assert summary["entry_ids"] == [77]
        kwargs = post.call_args.kwargs
        assert kwargs["reference_type"] == "FxGainLoss"
        assert kwargs["branch_id"] == 2 and kwargs["tenant_id"] == 1
        assert kwargs["date"] == datetime(2026, 9, 30)

    def test_ar_loss_posting(self):
        summary, post = self._post_ar(_sale(exchange_rate=Decimal("4")), rate=Decimal("3.5"))
        assert summary["ar_count"] == 1 and summary["ar_diff"] < 0
        lines = post.call_args.args[0]
        assert lines[0]["concept_code"] == "FX_LOSS" and lines[1]["concept_code"] == "AR"

    def _post_ap(self, purchase, balance=None, rate=Decimal("3.6")):
        from services import fx_revaluation_service as fx

        summary = {"ap_count": 0, "ap_diff": Decimal("0"), "entry_ids": [], "errors": []}
        entry = MagicMock(id=88)
        with (
            patch.object(fx, "_current_rate", return_value=rate),
            patch.object(fx, "_rate_error", return_value="rate missing"),
            patch.object(fx, "post_or_fail", return_value=entry) as post,
            patch.object(
                fx,
                "convert_and_quantize_aed",
                side_effect=lambda doc, cur, r, **kw: (Decimal(str(doc)) * r).quantize(Decimal("0.001")),
            ),
            patch.object(fx.db.session, "flush"),
        ):
            fx._post_ap_revaluation(
                [(purchase, balance if balance is not None else Decimal("350"))],
                "AED",
                1,
                datetime(2026, 9, 30, tzinfo=UTC),
                "2110",
                "6100",
                "7100",
                summary,
            )
        return summary, post

    def test_ap_missing_rate_and_skips(self):
        summary, post = self._post_ap(_purchase(), rate=None)
        assert summary["errors"] == ["rate missing Skipped Purchase #P-21."]
        post.assert_not_called()

        summary, post = self._post_ap(_purchase(exchange_rate=Decimal("3.5")), rate=Decimal("3.5"))
        assert summary["ap_count"] == 0 and post.call_count == 0

        # Invalid recorded original rate is rejected, not silently treated as 1.
        with pytest.raises(ValueError, match="original exchange rate"):
            self._post_ap(_purchase(exchange_rate=Decimal("0")), balance=Decimal("0.001"))

    def test_ap_loss_and_gain_legs(self):
        summary, post = self._post_ap(_purchase())
        assert summary["ap_count"] == 1 and summary["entry_ids"] == [88]
        lines = post.call_args.args[0]
        assert lines[0]["concept_code"] == "FX_LOSS" and lines[1]["concept_code"] == "AP"

        summary, post = self._post_ap(_purchase(exchange_rate=Decimal("4")), rate=Decimal("3.5"))
        lines = post.call_args.args[0]
        assert lines[0]["concept_code"] == "AP" and lines[1]["concept_code"] == "FX_GAIN"


class TestReversals:
    def _reverse(self, fn, ident, *, tenant_id=None, all_result=(), use_tenant=True):
        from services import fx_revaluation_service as fx

        q = _q(all_result)
        with (
            patch("models.gl.GLJournalEntry") as entry_cls,
            patch.object(fx, "tenant_query", return_value=q),
            patch.object(fx, "fx_savepoint"),
        ):
            entry_cls.query = q
            reversed_entry = MagicMock(id=555)
            for e in all_result:
                e.reverse_entry.return_value = reversed_entry
            result = fn(ident, tenant_id=tenant_id)
        return result, q, entry_cls

    def test_reverse_previous_revaluation_both_scopes(self):
        from services.fx_revaluation_service import reverse_previous_revaluation

        entry = MagicMock()
        ids, q, entry_cls = self._reverse(reverse_previous_revaluation, "2026-08", tenant_id=1, all_result=[entry])
        assert ids == [555]
        assert q.filter.call_count == 2
        assert "FX_REVALUATION|2026-08" in entry_cls.notes.like.call_args.args[0]
        assert "Reverse FX Revaluation — 2026-08" in entry.reverse_entry.call_args.kwargs["description"]

        ids, q, _ = self._reverse(reverse_previous_revaluation, "2026-08", tenant_id=None, all_result=[])
        assert ids == [] and q.filter.call_count == 1

    def test_reverse_sale_and_purchase_exact_suffix(self):
        from services.fx_revaluation_service import reverse_purchase_revaluation, reverse_sale_revaluation

        entry = MagicMock()
        ids, q, entry_cls = self._reverse(reverse_sale_revaluation, 5, tenant_id=3, all_result=[entry])
        assert ids == [555]
        assert entry_cls.notes.like.call_args.args[0] == "%|sale:5"
        assert "(settled)" in entry.reverse_entry.call_args.kwargs["description"]

        ids, q, entry_cls = self._reverse(reverse_purchase_revaluation, 7, tenant_id=None, all_result=[MagicMock()])
        assert ids == [555]
        assert entry_cls.notes.like.call_args.args[0] == "%|purchase:7"

    def test_settlement_wrappers_delegate(self):
        from services import fx_revaluation_service as fx

        with patch.object(fx, "reverse_sale_revaluation", return_value=[1]) as sale_rev:
            assert fx.revalue_sale_at_settlement(9, tenant_id=4) == [1]
        sale_rev.assert_called_once_with(9, tenant_id=4)

        with patch.object(fx, "reverse_purchase_revaluation", return_value=[2]) as purchase_rev:
            assert fx.revalue_purchase_at_settlement(10, tenant_id=5) == [2]
        purchase_rev.assert_called_once_with(10, tenant_id=5)
