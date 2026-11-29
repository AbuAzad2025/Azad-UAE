"""Wave 1B — commit-flag removal and fail-loud approval.

The three mutating service methods used to accept ``commit=True`` while both
branches only flushed. The flag is now a deprecated, ignored keyword: the
caller's ``atomic_transaction`` owns the commit, and the service always
flushes. Approval additionally refuses an entry that validation left in
``error`` status instead of reporting it as approved-and-posted.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from models.journal_entry_audit import JournalEntryAudit
from services.advanced_journal_manager import (
    AdvancedJournalEntryManager,
    JournalValidationError,
)
from services.gl_posting import GlPostingError


def _entry(status="draft", *, unbalanced=False):
    """A minimal in-memory entry with a balanced pair of GL lines."""
    debit = SimpleNamespace(
        debit=Decimal("200") if unbalanced else Decimal("100"),
        credit=Decimal("0"),
        account=None,
        description="debit",
    )
    credit = SimpleNamespace(debit=Decimal("0"), credit=Decimal("100"), account=None, description="credit")
    entry = MagicMock()
    entry.id = 7
    entry.tenant_id = 3
    entry.status = status
    entry.currency = "AED"
    entry.lines = [debit, credit]
    entry.to_dict.return_value = {"id": 7, "status": status}
    return entry


class TestDeprecatedCommitKeyword:
    """``commit=`` is accepted for compatibility but is never honoured."""

    @pytest.mark.parametrize("commit", [True, False, None])
    def test_validate_always_flushes_and_never_commits(self, mocker, commit):
        entry = _entry()
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        mock_db = mocker.patch("services.advanced_journal_manager.db")

        result = AdvancedJournalEntryManager.validate_entry(7, validated_by=1, commit=commit)

        assert result is entry
        assert entry.status == "validated"
        mock_db.session.flush.assert_called_once()
        mock_db.session.commit.assert_not_called()
        mock_db.session.rollback.assert_not_called()

    @pytest.mark.parametrize("commit", [True, False, None])
    def test_update_always_flushes_and_never_commits(self, mocker, commit):
        entry = _entry()
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        mock_db = mocker.patch("services.advanced_journal_manager.db")

        result = AdvancedJournalEntryManager.update_entry(7, {"description": "x"}, 1, commit=commit)

        assert result is entry
        assert entry.description == "x"
        mock_db.session.flush.assert_called_once()
        mock_db.session.commit.assert_not_called()
        mock_db.session.rollback.assert_not_called()

    @pytest.mark.parametrize("commit", [True, False, None])
    def test_post_always_flushes_and_never_commits(self, mocker, commit):
        entry = _entry(status="validated")
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        mock_db = mocker.patch("services.advanced_journal_manager.db")

        result = AdvancedJournalEntryManager.post_entry(7, posted_by=1, commit=commit)

        assert result is entry
        assert entry.status == "posted"
        assert entry.is_posted is True
        mock_db.session.flush.assert_called_once()
        mock_db.session.commit.assert_not_called()
        mock_db.session.rollback.assert_not_called()

    def test_omitted_commit_has_the_same_flush_only_behaviour(self, mocker):
        entry = _entry()
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        mock_db = mocker.patch("services.advanced_journal_manager.db")

        AdvancedJournalEntryManager.validate_entry(7, validated_by=1)

        mock_db.session.flush.assert_called_once()
        mock_db.session.commit.assert_not_called()


class TestApproveFailure:
    """An unvalidated (error) entry is never reported as an approved success."""

    def test_unbalanced_entry_raises_typed_error_and_stays_in_error(self, mocker):
        entry = _entry(unbalanced=True)
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        post = mocker.patch.object(AdvancedJournalEntryManager, "post_entry")
        mock_db = mocker.patch("services.advanced_journal_manager.db")

        with pytest.raises(JournalValidationError) as excinfo:
            AdvancedJournalEntryManager.approve_entry(7, approved_by=1, approval_notes="ok")

        assert entry.status == "error"
        assert entry.is_posted is False
        assert "validation_errors" in str(excinfo.value)
        assert "Balance" in entry.validation_errors
        assert "Balance" in str(excinfo.value)
        # Typed at both boundaries: an input-state ValueError and a GL refusal.
        assert isinstance(excinfo.value, ValueError)
        assert isinstance(excinfo.value, GlPostingError)
        post.assert_not_called()
        mock_db.session.commit.assert_not_called()

    def test_header_account_failure_also_raises(self, mocker):
        header = SimpleNamespace(is_header=True, full_name="Assets", explicit_account_allowed=False)
        entry = _entry()
        entry.lines[0].account = header
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        post = mocker.patch.object(AdvancedJournalEntryManager, "post_entry")
        mocker.patch("services.advanced_journal_manager.db")

        with pytest.raises(JournalValidationError, match="validation_errors"):
            AdvancedJournalEntryManager.approve_entry(7, approved_by=1)

        assert entry.status == "error"
        assert "Header account used" in entry.validation_errors
        post.assert_not_called()

    def test_only_validated_entries_are_posted(self, mocker):
        """validate_entry still gates posting: draft cannot be posted directly."""
        entry = _entry(status="draft")
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        mocker.patch("services.advanced_journal_manager.db")

        with pytest.raises(ValueError, match="must be validated"):
            AdvancedJournalEntryManager.post_entry(7, posted_by=1)
        assert entry.status == "draft"


class TestApproveSuccess:
    def test_valid_entry_is_validated_then_posted(self, mocker):
        entry = _entry()
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        audit = mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        mock_db = mocker.patch("services.advanced_journal_manager.db")

        result = AdvancedJournalEntryManager.approve_entry(7, approved_by=1, approval_notes="ok")

        assert result is entry
        assert entry.status == "posted"
        assert entry.is_posted is True
        assert entry.validation_errors is None
        # one audit from validate, one from post, no commit at either step
        assert audit.call_count == 2
        assert [call.args[1] for call in audit.call_args_list] == ["validate", "post"]
        assert mock_db.session.flush.call_count == 2
        mock_db.session.commit.assert_not_called()


class TestAuditRemainsAtomic:
    def test_validate_adds_audit_row_to_session_without_committing(self, mocker):
        entry = _entry()
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        mocker.patch.object(AdvancedJournalEntryManager, "_audit_actor", return_value=9)
        mock_db = mocker.patch("services.advanced_journal_manager.db")

        AdvancedJournalEntryManager.validate_entry(7, validated_by=1)

        mock_db.session.add.assert_called_once()
        audit = mock_db.session.add.call_args.args[0]
        assert isinstance(audit, JournalEntryAudit)
        assert audit.journal_entry_id == 7
        assert audit.tenant_id == 3
        assert audit.action == "validate"
        assert audit.performed_by == 9
        mock_db.session.flush.assert_called_once()
        mock_db.session.commit.assert_not_called()

    def test_log_audit_only_adds_and_never_commits(self, mocker):
        mocker.patch.object(AdvancedJournalEntryManager, "_audit_actor", return_value=4)
        mock_db = mocker.patch("services.advanced_journal_manager.db")
        entry = SimpleNamespace(id=11, tenant_id=5, created_by=None)

        AdvancedJournalEntryManager._log_audit(entry, "post", {"status": "validated"}, {"status": "posted"}, "r")

        audit = mock_db.session.add.call_args.args[0]
        assert isinstance(audit, JournalEntryAudit)
        assert audit.journal_entry_id == 11
        assert audit.tenant_id == 5
        assert audit.performed_by == 4
        mock_db.session.commit.assert_not_called()
