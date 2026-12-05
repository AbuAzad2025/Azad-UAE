"""Real coverage tests for services/gl_posting.py.

Exercises the idempotency marker/claim/lock paths, base-currency conversion
plug, and every typed rejection in the posting gateway.  DB and GL boundaries
are mocked; the gateway itself is executed.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

MODULE = "services.gl_posting"


def _lines(amount="10"):
    return [
        {"account": "5100", "debit": Decimal(amount), "credit": Decimal("0")},
        {"account": "4100", "debit": Decimal("0"), "credit": Decimal(amount)},
    ]


def _chain(first_result=None):
    q = MagicMock()
    q.filter.return_value = q
    q.filter_by.return_value = q
    q.with_for_update.return_value = q
    q.first.return_value = first_result
    return q


class TestHelpers:
    def test_scope_key_and_marker_are_stable_and_bounded(self):
        from services.gl_posting import _idempotency_marker, _idempotency_scope_key

        key = _idempotency_scope_key("Sale", 42, "K")
        assert len(key) == 64 and key == _idempotency_scope_key("Sale", 42, "K")
        assert key != _idempotency_scope_key("Sale", 43, "K")
        assert _idempotency_marker("K") == "IDEMPOTENT|K|"

    def test_escape_like(self):
        from services.gl_posting import _escape_like

        assert _escape_like("a%b_c\\d") == "a\\%b\\_c\\\\d"

    def test_find_idempotent_entry_uses_lock_and_escaped_marker(self):
        from services.gl_posting import _find_idempotent_entry

        entry = MagicMock(id=1)
        q = _chain(entry)
        with patch("models.GLJournalEntry") as model:
            model.query = q
            found = _find_idempotent_entry(tenant_id=3, reference_type="Sale", reference_id=9, idempotency_key="K%_")
        assert found is entry
        assert q.with_for_update.call_args.kwargs == {"of": model}
        assert model.notes.like.call_args.args[0] == "IDEMPOTENT|K\\%\\_|%"
        assert model.notes.like.call_args.kwargs == {"escape": "\\"}

    def test_entry_from_claim_rejects_non_integer_and_missing_entry(self):
        from services.gl_posting import _entry_from_claim

        with patch(f"{MODULE}.db.session.get") as get:
            assert _entry_from_claim(SimpleNamespace(response_body="not-an-id")) is None
            get.assert_not_called()
            assert _entry_from_claim(SimpleNamespace(response_body=None)) is None
            assert _entry_from_claim(SimpleNamespace(response_body="12")) is get.return_value

    def test_claim_idempotency_success(self):
        from services.gl_posting import _claim_idempotency

        with (
            patch("models.IdempotencyKey") as key_cls,
            patch(f"{MODULE}.db.session.begin_nested"),
            patch(f"{MODULE}.db.session.add"),
            patch(f"{MODULE}.db.session.flush"),
            patch.object(key_cls, "query"),
        ):
            claim, replayed = _claim_idempotency(
                tenant_id=1, reference_type="Sale", reference_id=2, idempotency_key="K", user_id=7
            )
        assert claim is not None and replayed is None
        assert key_cls.call_args.kwargs["status"] == key_cls.STATUS_IN_PROGRESS
        assert key_cls.call_args.kwargs["endpoint"] == "gl_posting"

    def test_claim_idempotency_integrity_error_with_completed_winner(self):
        from services.gl_posting import _claim_idempotency

        winner = SimpleNamespace(response_body="55")
        q = _chain(winner)
        with (
            patch("models.IdempotencyKey") as key_cls,
            patch(f"{MODULE}.db.session.begin_nested", side_effect=IntegrityError("i", "p", "s")),
            patch.object(key_cls, "query", q),
            patch(f"{MODULE}.db.session.get", return_value=MagicMock(id=55, status="posted")) as get,
        ):
            claim, replayed = _claim_idempotency(
                tenant_id=1, reference_type="Sale", reference_id=2, idempotency_key="K", user_id=None
            )
        assert claim is None and replayed.id == 55
        assert q.with_for_update.call_args.kwargs == {"of": key_cls}
        get.assert_called_once()

    @pytest.mark.parametrize("response_body", ["garbage", None])
    def test_claim_idempotency_winner_without_entry(self, response_body):
        from services.gl_posting import _claim_idempotency

        q = _chain(SimpleNamespace(response_body=response_body))
        with (
            patch("models.IdempotencyKey") as key_cls,
            patch(f"{MODULE}.db.session.begin_nested", side_effect=IntegrityError("i", "p", "s")),
            patch.object(key_cls, "query", q),
        ):
            claim, replayed = _claim_idempotency(
                tenant_id=1, reference_type="Sale", reference_id=2, idempotency_key="K", user_id=None
            )
        assert claim is None and replayed is None

    def test_claim_idempotency_no_winner(self):
        from services.gl_posting import _claim_idempotency

        q = _chain(None)
        with (
            patch("models.IdempotencyKey") as key_cls,
            patch(f"{MODULE}.db.session.begin_nested", side_effect=IntegrityError("i", "p", "s")),
            patch.object(key_cls, "query", q),
        ):
            assert _claim_idempotency(
                tenant_id=1, reference_type="Sale", reference_id=2, idempotency_key="K", user_id=None
            ) == (None, None)

    def test_unposted_winner_entry_is_never_replayed(self):
        """A claim pointing at a draft/error entry must not hide that failure."""
        from services.gl_posting import _claim_idempotency

        q = _chain(SimpleNamespace(response_body="55"))
        with (
            patch("models.IdempotencyKey") as key_cls,
            patch(f"{MODULE}.db.session.begin_nested", side_effect=IntegrityError("i", "p", "s")),
            patch.object(key_cls, "query", q),
            patch(f"{MODULE}.db.session.get", return_value=SimpleNamespace(id=55, status="error")),
        ):
            claim, replayed = _claim_idempotency(
                tenant_id=1, reference_type="Sale", reference_id=2, idempotency_key="K", user_id=None
            )
        assert claim is None and replayed is None

    def test_failed_claim_is_reopened_for_retry(self):
        from models import IdempotencyKey
        from services.gl_posting import _claim_idempotency

        winner = SimpleNamespace(status=IdempotencyKey.STATUS_FAILED, response_body="55", completed_at="old")
        failed_status = IdempotencyKey.STATUS_FAILED
        in_progress_status = IdempotencyKey.STATUS_IN_PROGRESS
        q = _chain(winner)
        with (
            patch("models.IdempotencyKey") as key_cls,
            patch(f"{MODULE}.db.session.begin_nested", side_effect=IntegrityError("i", "p", "s")),
            patch.object(key_cls, "query", q),
            patch(f"{MODULE}.db.session.flush") as flush,
        ):
            key_cls.STATUS_FAILED = failed_status
            key_cls.STATUS_IN_PROGRESS = in_progress_status
            claim, replayed = _claim_idempotency(
                tenant_id=1, reference_type="Sale", reference_id=2, idempotency_key="K", user_id=None
            )
        assert claim is winner and replayed is None
        assert winner.status == in_progress_status
        assert winner.response_body is None and winner.completed_at is None
        flush.assert_called_once()


class TestNormalization:
    def test_original_amounts_preserved_and_rounding_plug_applied(self):
        from services.gl_posting import _normalize_lines_to_base

        # The debit side is 0.001 heavier than credit; the deterministic plug
        # takes that fil off the largest debit line.
        with patch(f"{MODULE}.convert_and_quantize_aed", side_effect=lambda *a, **kw: Decimal(str(a[0]))):
            lines = _normalize_lines_to_base(
                [
                    {"account": "a", "debit": Decimal("10.001"), "credit": Decimal("10")},
                    {"account": "b", "debit": Decimal("0"), "credit": Decimal("0")},
                ],
                currency="USD",
                exchange_rate=Decimal("1"),
                base_currency="AED",
                tenant_id=1,
            )
        assert lines[0]["original_debit"] == Decimal("10.001")
        assert lines[0]["original_credit"] == Decimal("10")
        assert lines[0]["debit"] == Decimal("10")
        assert sum(line["debit"] for line in lines) == sum(line["credit"] for line in lines)

    def test_plug_reacts_to_credit_heavier_side(self):
        from services.gl_posting import _normalize_lines_to_base

        with patch(f"{MODULE}.convert_and_quantize_aed", side_effect=lambda *a, **kw: Decimal(str(a[0]))):
            lines = _normalize_lines_to_base(
                [
                    {"account": "a", "debit": Decimal("1"), "credit": Decimal("1.001")},
                    {"account": "b", "debit": Decimal("0"), "credit": Decimal("0")},
                ],
                currency="AED",
                exchange_rate=Decimal("1"),
                base_currency="AED",
                tenant_id=1,
            )
        assert lines[0]["credit"] == Decimal("1")
        assert sum(line["debit"] for line in lines) == sum(line["credit"] for line in lines)

    def test_no_plug_when_difference_is_larger_than_quantum(self):
        from services.gl_posting import _normalize_lines_to_base

        with patch(f"{MODULE}.convert_and_quantize_aed", side_effect=lambda *a, **kw: Decimal(str(a[0]))):
            lines = _normalize_lines_to_base(
                [
                    {"account": "a", "debit": Decimal("2"), "credit": Decimal("0")},
                    {"account": "b", "debit": Decimal("0"), "credit": Decimal("1")},
                ],
                currency="AED",
                exchange_rate=Decimal("1"),
                base_currency="AED",
                tenant_id=1,
            )
        assert lines[0]["debit"] == Decimal("2")


class TestAssertBalancedLines:
    def test_explicit_tolerance_and_default_path(self):
        from services.gl_posting import assert_balanced_lines

        assert_balanced_lines(_lines(), currency="USD")
        assert_balanced_lines(
            [
                {"debit": Decimal("10"), "credit": Decimal("0")},
                {"debit": Decimal("0"), "credit": Decimal("9")},
            ],
            tolerance=Decimal("1"),
        )
        with pytest.raises(Exception):
            assert_balanced_lines(
                [
                    {"debit": Decimal("10"), "credit": Decimal("0")},
                    {"debit": Decimal("0"), "credit": Decimal("9")},
                ],
                currency="USD",
            )


class TestPostOrFail:
    def _post(self, lines=None, **kwargs):
        defaults = {
            "description": "unit posting",
            "reference_type": "UnitRef",
            "reference_id": 99,
            "currency": "AED",
            "tenant_id": 1,
            "user_id": None,
        }
        defaults.update(kwargs)
        return __import__("services.gl_posting", fromlist=["post_or_fail"]).post_or_fail(
            lines if lines is not None else _lines(), **defaults
        )

    def test_tenant_mismatch_is_rejected_before_any_work(self):
        from services.gl_posting import GlPostingError

        with patch(f"{MODULE}.assert_caller_tenant", side_effect=GlPostingError("cross tenant")):
            with pytest.raises(GlPostingError, match="cross tenant"):
                self._post()

    def test_currency_resolution_falls_back_on_lookup_error(self):
        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.db.session.get", return_value=None),
            patch(f"{MODULE}.resolve_default_currency", side_effect=LookupError("no tenant")),
            patch("utils.tenanting.get_active_tenant_id", return_value=None),
            patch(f"{MODULE}.get_system_default_currency", return_value="AED") as default,
            patch(f"{MODULE}.assert_balanced_lines") as balanced,
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}.GLService.create_journal_entry") as create,
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.validate_entry") as validate,
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.post_entry") as post,
        ):
            create.return_value = SimpleNamespace(id=3, tenant_id=1, status="draft")
            validate.return_value = SimpleNamespace(status="validated")
            post.return_value = SimpleNamespace(id=3, status="posted")
            result = __import__("services.gl_posting", fromlist=["post_or_fail"]).post_or_fail(
                _lines(), description="unit", tenant_id=1, currency=None
            )
        assert result.status == "posted"
        default.assert_called_once_with()
        assert balanced.call_args.kwargs["currency"] == "AED"

    def test_empty_lines_are_rejected(self):
        from services.gl_posting import GlPostingError

        with patch(f"{MODULE}.assert_caller_tenant"), pytest.raises(GlPostingError):
            self._post(lines=[])

    def test_legacy_marker_replay_short_circuits_validation(self):
        existing = MagicMock(id=42)
        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}._find_idempotent_entry", return_value=existing) as find,
            patch(f"{MODULE}.assert_balanced_lines") as balanced,
        ):
            assert self._post(idempotency_key="K") is existing
        find.assert_called_once()
        balanced.assert_not_called()

    def test_claim_replay_returns_winners_entry(self):
        replayed = MagicMock(id=43)
        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}._find_idempotent_entry", return_value=None),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}._claim_idempotency", return_value=(None, replayed)),
            patch(f"{MODULE}.GLService.create_journal_entry") as create,
        ):
            assert self._post(idempotency_key="K") is replayed
        create.assert_not_called()

    def test_claim_without_posted_entry_refuses(self):
        from services.gl_posting import GlPostingError

        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}._find_idempotent_entry", return_value=None),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}._claim_idempotency", return_value=(None, None)),
        ):
            with pytest.raises(GlPostingError):
                self._post(idempotency_key="K")

    def test_claim_is_completed_only_after_entry_is_posted(self):
        from models import IdempotencyKey

        entry = SimpleNamespace(id=5, tenant_id=1, status="draft")
        claim = MagicMock(status=IdempotencyKey.STATUS_IN_PROGRESS)
        observed_status_at_post: list[str] = []

        def _post_entry(**kwargs):
            observed_status_at_post.append(claim.status)
            return SimpleNamespace(id=5, tenant_id=1, status="posted")

        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}._claim_idempotency", return_value=(claim, None)),
            patch(f"{MODULE}.GLService.create_journal_entry", return_value=entry),
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.validate_entry") as validate,
            patch(
                "services.advanced_journal_manager.AdvancedJournalEntryManager.post_entry",
                side_effect=_post_entry,
            ),
        ):
            validate.return_value = SimpleNamespace(status="validated")
            result = self._post(idempotency_key="K")

        assert result.status == "posted"
        assert observed_status_at_post == [IdempotencyKey.STATUS_IN_PROGRESS]
        assert claim.status == IdempotencyKey.STATUS_COMPLETED
        assert claim.response_body == "5"

    def test_invalid_rate_only_refused_for_foreign_currency(self):
        from services.gl_posting import GlPostingError

        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}._normalize_lines_to_base") as normalize,
            patch(f"{MODULE}.GLService.create_journal_entry") as create,
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.validate_entry") as validate,
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.post_entry") as post,
        ):
            create.return_value = SimpleNamespace(id=3, tenant_id=1)
            validate.return_value = SimpleNamespace(status="validated")
            post.return_value = SimpleNamespace(id=3, status="posted")
            with pytest.raises(GlPostingError):
                self._post(currency="USD", exchange_rate=0)
            assert normalize.call_count == 0

            # A provided invalid rate is rejected even for a base-currency
            # entry; only a *missing* rate may be parity. Nothing is silently
            # reset to 1.
            normalize.reset_mock()
            with pytest.raises(GlPostingError):
                self._post(currency="AED", exchange_rate=0)
            assert normalize.call_count == 0

    def test_claim_completed_and_validation_failure(self):
        from services.gl_posting import GlPostingError

        claim = MagicMock()
        entry = SimpleNamespace(id=314, tenant_id=1, status="draft")
        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}._claim_idempotency", return_value=(claim, None)),
            patch(f"{MODULE}.GLService.create_journal_entry", return_value=entry),
            patch(f"{MODULE}.db.session.flush") as flush,
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.validate_entry") as validate,
        ):
            validate.return_value = SimpleNamespace(status="error", validation_errors=["bad account"])
            with pytest.raises(GlPostingError, match="Validation failed"):
                self._post(idempotency_key="K")

        from models import IdempotencyKey

        # The claim must not look completed after a failed validation: a
        # retry must never replay the draft/error entry as a posted one.
        assert claim.status == IdempotencyKey.STATUS_FAILED
        assert claim.response_body is None
        assert claim.completed_at is None
        flush.assert_called_once()

    def test_typed_domain_failures_pass_through_unchanged(self):
        from services.gl_account_resolver import GLMappingError
        from services.gl_posting import GlPostingError
        from utils.field_validators import FieldValidationError

        for exc in (
            GlPostingError("typed"),
            GLMappingError(tenant_id=1, concept_code="X", branch_id=None, issue="missing"),
            FieldValidationError("field"),
        ):
            with (
                patch(f"{MODULE}.assert_caller_tenant"),
                patch(f"{MODULE}.assert_balanced_lines"),
                patch(f"{MODULE}.assert_period_open"),
                patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
                patch(f"{MODULE}.GLService.create_journal_entry", side_effect=exc),
            ):
                with pytest.raises(type(exc)) as caught:
                    self._post()
                assert caught.value is exc

    def test_generic_failure_is_wrapped_but_claim_failures_are_not(self):
        from services.gl_posting import GlPostingError

        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}.GLService.create_journal_entry", side_effect=ValueError("boom")),
        ):
            with pytest.raises(GlPostingError, match="boom"):
                self._post()

        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}._claim_idempotency", side_effect=GlPostingError("already claimed")),
        ):
            with pytest.raises(GlPostingError, match="already claimed"):
                self._post(idempotency_key="K")

    def test_posting_happy_path_forwards_commit_and_notes(self):
        entry = SimpleNamespace(id=5, tenant_id=9, status="posted")
        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}._claim_idempotency", return_value=(MagicMock(), None)),
            patch(f"{MODULE}.GLService.create_journal_entry", return_value=entry) as create,
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.validate_entry") as validate,
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.post_entry") as post,
        ):
            validate.return_value = SimpleNamespace(status="validated")
            post.return_value = entry
            result = self._post(tenant_id=9, commit=True, idempotency_key="K")
        assert result is entry
        assert create.call_args.kwargs["notes"] == "IDEMPOTENT|K|"
        assert create.call_args.kwargs["entry_type"] == "auto"
        assert post.call_args.kwargs["commit"] is True
        assert post.call_args.kwargs["tenant_id"] == 9

    def test_claim_context_lookup_failure_skips_claim(self):
        entry = SimpleNamespace(id=6, tenant_id=1, status="posted")
        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch("utils.tenanting.get_active_tenant_id", side_effect=RuntimeError("no context")),
            patch(f"{MODULE}._claim_idempotency") as claim,
            patch(f"{MODULE}.GLService.create_journal_entry", return_value=entry),
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.validate_entry") as validate,
            patch("services.advanced_journal_manager.AdvancedJournalEntryManager.post_entry") as post,
        ):
            validate.return_value = SimpleNamespace(status="validated")
            post.return_value = entry
            assert self._post(tenant_id=None, idempotency_key="K") is entry
        claim.assert_not_called()

    def test_generic_claim_failure_is_wrapped(self):
        from services.gl_posting import GlPostingError

        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch(f"{MODULE}._claim_idempotency", side_effect=RuntimeError("claim table down")),
        ):
            with pytest.raises(GlPostingError, match="claim table down"):
                self._post(idempotency_key="K")

    def test_claim_tenant_falls_back_to_active_context(self):
        from services.gl_posting import GlPostingError

        with (
            patch(f"{MODULE}.assert_caller_tenant"),
            patch(f"{MODULE}.assert_balanced_lines"),
            patch(f"{MODULE}.assert_period_open"),
            patch(f"{MODULE}.resolve_tenant_base_currency", return_value="AED"),
            patch("utils.tenanting.get_active_tenant_id", return_value=6) as active,
            patch(f"{MODULE}._claim_idempotency", return_value=(None, None)),
        ):
            with pytest.raises(GlPostingError):
                self._post(tenant_id=None, idempotency_key="K")
        active.assert_called_once()
