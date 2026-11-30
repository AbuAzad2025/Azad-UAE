"""Wave 2C — durable GL posting idempotency and single-sourced tolerance.

The old read-then-insert check used a text prefix in ``notes`` and no lock, so
two concurrent identical postings could both succeed: each journal entry was
balanced, so the trial balance never revealed the duplicate. These tests pin
the unique-key claim in ``idempotency_keys``, the legacy marker replay, and the
fact that this flush-only gateway never ends the caller's transaction.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from models import GLJournalEntry, IdempotencyKey
from services.gl_posting import (
    GlPostingError,
    UnbalancedJournalEntryError,
    _idempotency_marker,
    _idempotency_scope_key,
    assert_balanced_lines,
    post_or_fail,
)

_REF_TYPE = "w2c_idem"
_KEY = "W2C-IDEM-KEY"
_ENTRY_DATE = datetime(2026, 6, 15, tzinfo=UTC)
_ENDPOINT = "gl_posting"


def _ref_id():
    return int(uuid.uuid4().int % 1_000_000_000)


def _lines(amount="10"):
    return [
        {"account_code": "5100", "debit": Decimal(amount), "credit": Decimal("0")},
        {"account_code": "4100", "debit": Decimal("0"), "credit": Decimal(amount)},
    ]


def _seed_posted_entry(db_session, tenant_id, ref_id, *, notes=None):
    entry = GLJournalEntry(
        tenant_id=tenant_id,
        entry_number=f"JE-W2C-{uuid.uuid4().hex[:10]}",
        entry_date=_ENTRY_DATE,
        description="seeded idempotent posting",
        reference_type=_REF_TYPE,
        reference_id=ref_id,
        currency="AED",
        total_debit=Decimal("10.000"),
        total_credit=Decimal("10.000"),
        status="posted",
        is_posted=True,
        notes=notes,
    )
    db_session.add(entry)
    db_session.flush()
    return entry


def _seed_claim(db_session, tenant_id, ref_id, *, entry_id=None, status=None, key=_KEY):
    claim = IdempotencyKey(
        tenant_id=tenant_id,
        endpoint=_ENDPOINT,
        key=_idempotency_scope_key(_REF_TYPE, ref_id, key),
        request_hash="w2c-request-hash",
        status=status or IdempotencyKey.STATUS_COMPLETED,
        response_body=str(entry_id) if entry_id is not None else None,
    )
    db_session.add(claim)
    db_session.flush()
    return claim


def _entries(db_session, tenant_id, ref_id):
    return (
        GLJournalEntry.query.filter_by(
            tenant_id=tenant_id,
            reference_type=_REF_TYPE,
            reference_id=ref_id,
        )
        .order_by(GLJournalEntry.id)
        .all()
    )


def _post(db_session, tenant, ref_id, *, key=_KEY):
    return post_or_fail(
        _lines(),
        description="W2C idempotent posting",
        reference_type=_REF_TYPE,
        reference_id=ref_id,
        date=_ENTRY_DATE,
        currency="AED",
        tenant_id=tenant.id,
        user_id=None,
        idempotency_key=key,
    )


class TestIdempotentPosting:
    def test_sequential_replay_returns_existing_entry_and_claims_once(self, db_session, sample_tenant, mocker):
        ref_id = _ref_id()
        first = _post(db_session, sample_tenant, ref_id)
        assert first.status == "posted"
        assert first.notes == _idempotency_marker(_KEY)
        assert len(_entries(db_session, sample_tenant.id, ref_id)) == 1

        expected_key = _idempotency_scope_key(_REF_TYPE, ref_id, _KEY)
        claim = IdempotencyKey.query.filter_by(
            tenant_id=sample_tenant.id,
            endpoint=_ENDPOINT,
            key=expected_key,
        ).one()
        assert claim.status == IdempotencyKey.STATUS_COMPLETED
        assert claim.response_body == str(first.id)

        create = mocker.patch(
            "services.gl_posting.GLService.create_journal_entry",
            side_effect=AssertionError("duplicate posting reached GLService"),
        )
        second = _post(db_session, sample_tenant, ref_id)
        assert second.id == first.id
        assert create.call_count == 0
        assert len(_entries(db_session, sample_tenant.id, ref_id)) == 1

    def test_lost_unique_key_race_replays_winner_entry(self, db_session, sample_tenant, mocker):
        """A competing writer owns the key: the duplicate INSERT must lose."""
        ref_id = _ref_id()
        winner = _seed_posted_entry(db_session, sample_tenant.id, ref_id)
        _seed_claim(db_session, sample_tenant.id, ref_id, entry_id=winner.id)
        create = mocker.patch(
            "services.gl_posting.GLService.create_journal_entry",
            side_effect=AssertionError("duplicate posting reached GLService"),
        )

        replayed = _post(db_session, sample_tenant, ref_id)

        assert replayed.id == winner.id
        assert create.call_count == 0
        assert len(_entries(db_session, sample_tenant.id, ref_id)) == 1

    def test_claimed_key_without_a_posted_entry_is_refused(self, db_session, sample_tenant, mocker):
        ref_id = _ref_id()
        _seed_claim(db_session, sample_tenant.id, ref_id, entry_id=None)
        create = mocker.patch(
            "services.gl_posting.GLService.create_journal_entry",
            side_effect=AssertionError("duplicate posting reached GLService"),
        )

        with pytest.raises(GlPostingError, match="مفتاح التكرار"):
            _post(db_session, sample_tenant, ref_id)

        assert create.call_count == 0
        assert _entries(db_session, sample_tenant.id, ref_id) == []

    def test_legacy_marker_without_claim_is_still_honored(self, db_session, sample_tenant, mocker):
        ref_id = _ref_id()
        legacy = _seed_posted_entry(
            db_session,
            sample_tenant.id,
            ref_id,
            notes=f"{_idempotency_marker(_KEY)}first attempt",
        )
        create = mocker.patch(
            "services.gl_posting.GLService.create_journal_entry",
            side_effect=AssertionError("legacy replay reached GLService"),
        )

        replayed = _post(db_session, sample_tenant, ref_id)

        assert replayed.id == legacy.id
        assert create.call_count == 0
        assert IdempotencyKey.query.filter_by(tenant_id=sample_tenant.id, endpoint=_ENDPOINT).count() == 0

    def test_marker_like_wildcards_in_the_key_do_not_overmatch(self, db_session, sample_tenant):
        ref_id = _ref_id()
        other = _seed_posted_entry(
            db_session,
            sample_tenant.id,
            ref_id,
            notes=f"{_idempotency_marker('W2C%_OTHER')}first attempt",
        )
        first = _post(db_session, sample_tenant, ref_id, key="A%B")
        replayed = _post(db_session, sample_tenant, ref_id, key="A%B")

        assert first.id != other.id
        assert replayed.id == first.id
        # Only the seeded legacy row and this posting's single entry exist:
        # an unescaped LIKE would have replayed the other key's entry instead.
        assert len(_entries(db_session, sample_tenant.id, ref_id)) == 2

    def test_unbalanced_entry_with_a_fresh_key_is_rejected_and_claims_nothing(self, db_session, sample_tenant):
        ref_id = _ref_id()
        unbalanced = [
            {"account_code": "5100", "debit": Decimal("10"), "credit": Decimal("0")},
            {"account_code": "4100", "debit": Decimal("0"), "credit": Decimal("5")},
        ]
        with pytest.raises(UnbalancedJournalEntryError):
            post_or_fail(
                unbalanced,
                description="W2C unbalanced",
                reference_type=_REF_TYPE,
                reference_id=ref_id,
                date=_ENTRY_DATE,
                currency="AED",
                tenant_id=sample_tenant.id,
                idempotency_key="W2C-UNBALANCED",
            )

        assert _entries(db_session, sample_tenant.id, ref_id) == []
        assert (
            IdempotencyKey.query.filter_by(
                tenant_id=sample_tenant.id,
                endpoint=_ENDPOINT,
                key=_idempotency_scope_key(_REF_TYPE, ref_id, "W2C-UNBALANCED"),
            ).count()
            == 0
        )

    def test_posting_and_replay_never_commit_or_rollback(self, db_session, sample_tenant, mocker):
        commit = mocker.patch("services.gl_posting.db.session.commit")
        rollback = mocker.patch("services.gl_posting.db.session.rollback")
        ref_id = _ref_id()
        first = _post(db_session, sample_tenant, ref_id)
        replayed = _post(db_session, sample_tenant, ref_id)

        assert replayed.id == first.id
        commit.assert_not_called()
        rollback.assert_not_called()


class TestSharedBalanceTolerance:
    def test_assert_balanced_lines_uses_canonical_helper(self, mocker):
        helper = mocker.patch("services.gl_posting.balance_tolerance", return_value=Decimal("1"))
        lines = [
            {"debit": Decimal("10"), "credit": Decimal("0")},
            {"debit": Decimal("0"), "credit": Decimal("10.5")},
        ]

        assert_balanced_lines(lines, currency="AED")

        helper.assert_called_once_with("AED")

    def test_no_local_fallback_constants_remain(self):
        import services.gl_posting as gl_posting

        for name in ("_CURRENCY_TOLERANCE", "_DEFAULT_TOLERANCE", "_balance_tolerance"):
            assert not hasattr(gl_posting, name)

        # Strict precision survives the removal of the local fallback map.
        lines = [
            {"debit": Decimal("1.000001"), "credit": Decimal("0")},
            {"debit": Decimal("0"), "credit": Decimal("1.000002")},
        ]
        assert_balanced_lines(lines, currency="jod")

        with pytest.raises(UnbalancedJournalEntryError):
            assert_balanced_lines(
                [
                    {"debit": Decimal("10"), "credit": Decimal("0")},
                    {"debit": Decimal("0"), "credit": Decimal("10.01")},
                ],
                currency="AED",
            )
