"""Real coverage tests for services/advanced_journal_manager.py.

Targets the arcs the existing suite leaves open: date/number normalizers,
tenant lookup fallbacks, balanced-update and unknown-field handling, the
no-reversal branch of the reversal flow, system-actor resolution, audit
attribution under a request context, and the cross-tenant audit block.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.advanced_journal_manager import (
    AdvancedJournalEntryManager,
    _as_datetime,
    _audit_value,
)


class TestNormalizers:
    def test_as_datetime_none_and_datetime_passthrough(self):
        assert _as_datetime(None) is None
        stamp = datetime(2026, 1, 1, tzinfo=UTC)
        assert _as_datetime(stamp) is stamp

    def test_as_datetime_date_becomes_aware_datetime(self):
        out = _as_datetime(date(2026, 6, 15))
        assert isinstance(out, datetime)
        assert out.tzinfo is not None
        assert out.date() == date(2026, 6, 15)

    def test_as_datetime_iso_string_without_tz_is_made_aware(self):
        out = _as_datetime("2026-06-15T10:30:00")
        assert out.tzinfo is not None
        assert out.hour == 10

    def test_as_datetime_zulu_string_keeps_utc(self):
        out = _as_datetime("2026-06-15T10:30:00Z")
        assert out.tzinfo is not None
        assert out.hour == 10

    def test_as_datetime_non_iso_falls_back_to_prefix_parse(self):
        # fromisoformat rejects the trailing text; the fallback reads the
        # leading YYYY-MM-DD, which is the form legacy form posts used.
        out = _as_datetime("2026-06-15 legacy-format")
        assert out.date() == date(2026, 6, 15)
        assert out.tzinfo is not None

    def test_as_datetime_unknown_type_is_returned_unchanged(self):
        marker = object()
        assert _as_datetime(marker) is marker

    def test_audit_value_decimal_to_str_and_passthrough(self):
        assert _audit_value(Decimal("12.340")) == "12.340"
        assert _audit_value("plain") == "plain"
        assert _audit_value(None) is None


class TestEntryLookup:
    def test_negative_tenant_id_is_not_found(self, mocker):
        from werkzeug.exceptions import NotFound

        mocker.patch("utils.gl_tenant.active_tenant_id", return_value=None)
        with pytest.raises(NotFound):
            AdvancedJournalEntryManager._entry_or_404(1, tenant_id=-1)

    def test_no_active_tenant_after_resolver_returns_none_is_not_found(self, mocker):
        from werkzeug.exceptions import NotFound

        mocker.patch("utils.gl_tenant.active_tenant_id", return_value=None)
        mocker.patch("utils.tenanting.require_active_tenant_id", return_value=None)
        with pytest.raises(NotFound):
            AdvancedJournalEntryManager._entry_or_404(1)


class TestUpdateEntryBranches:
    def test_balanced_update_with_unknown_field(self, mocker):
        class _Entry:
            status = "draft"
            id = 1
            description = "original"
            updated_at = None

            def to_dict(self):
                return {"id": self.id, "description": self.description}

        entry = _Entry()
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        mock_db = mocker.patch("services.advanced_journal_manager.db")

        out = AdvancedJournalEntryManager.update_entry(
            1,
            {
                "lines": [{"debit": 5, "credit": 5}],
                "not_a_column": "ignored",
                "description": "updated",
            },
            updated_by=7,
        )

        assert out.description == "updated"
        assert not hasattr(out, "not_a_column")
        mock_db.session.flush.assert_called_once()
        mock_db.session.commit.assert_not_called()


class TestReversalWithoutMirrorEntry:
    def test_reverse_without_creating_reversal_entry(self, mocker):
        entry = MagicMock(status="posted", is_reversed=False, id=1)
        entry.to_dict.side_effect = [{"id": 1}, {"id": 1}]
        mocker.patch.object(AdvancedJournalEntryManager, "_entry_or_404", return_value=entry)
        audit = mocker.patch.object(AdvancedJournalEntryManager, "_log_audit")
        mock_db = mocker.patch("services.advanced_journal_manager.db")

        out = AdvancedJournalEntryManager.reverse_entry_advanced(
            1, reversed_by=7, reason="void", create_reversal_entry=False
        )

        assert out is None
        audit.assert_called_once()
        mock_db.session.flush.assert_called_once()


class TestActorResolution:
    def test_system_actor_prefers_seeded_system_user(self, mocker):
        query = mocker.patch("models.User.query")
        query.filter_by.return_value.first.return_value = SimpleNamespace(id=11)
        assert AdvancedJournalEntryManager._system_actor_id() == 11

    def test_system_actor_falls_back_to_owner(self, mocker):
        query = mocker.patch("models.User.query")
        query.filter_by.return_value.first.side_effect = [None, SimpleNamespace(id=12)]
        assert AdvancedJournalEntryManager._system_actor_id() == 12

    def test_system_actor_query_failure_uses_created_by(self, mocker):
        query = mocker.patch("models.User.query")
        query.filter_by.side_effect = RuntimeError("db down")
        assert AdvancedJournalEntryManager._system_actor_id(SimpleNamespace(created_by="13")) == 13

    def test_system_actor_non_numeric_created_by_uses_anchor(self, mocker):
        query = mocker.patch("models.User.query")
        query.filter_by.side_effect = RuntimeError("db down")
        assert AdvancedJournalEntryManager._system_actor_id(SimpleNamespace(created_by="not-an-id")) == 1

    def test_system_actor_without_entry_uses_anchor(self, mocker):
        query = mocker.patch("models.User.query")
        query.filter_by.return_value.first.return_value = None
        assert AdvancedJournalEntryManager._system_actor_id() == 1

    def test_audit_actor_uses_authenticated_principal(self, mocker):
        mocker.patch("flask.has_request_context", return_value=True)
        mocker.patch("flask_login.current_user", SimpleNamespace(is_authenticated=True, id=77))
        assert AdvancedJournalEntryManager._audit_actor() == 77

    def test_audit_actor_request_failure_falls_back_to_system(self, mocker):
        class BrokenUser:
            @property
            def is_authenticated(self):
                raise RuntimeError("proxy down")

        mocker.patch("flask.has_request_context", return_value=True)
        mocker.patch("flask_login.current_user", BrokenUser())
        query = mocker.patch("models.User.query")
        query.filter_by.return_value.first.return_value = None
        assert AdvancedJournalEntryManager._audit_actor() == 1

    def test_audit_actor_anonymous_request_falls_back_to_system(self, mocker):
        mocker.patch("flask.has_request_context", return_value=True)
        mocker.patch("flask_login.current_user", SimpleNamespace(is_authenticated=False, id=None))
        query = mocker.patch("models.User.query")
        query.filter_by.return_value.first.return_value = SimpleNamespace(id=21)
        assert AdvancedJournalEntryManager._audit_actor() == 21

    def test_audit_actor_without_request_context_uses_system(self, mocker):
        mocker.patch("flask.has_request_context", return_value=False)
        query = mocker.patch("models.User.query")
        query.filter_by.return_value.first.return_value = SimpleNamespace(id=31)
        assert AdvancedJournalEntryManager._audit_actor() == 31


class TestCrossTenantAuditBlock:
    def test_integer_entry_from_other_tenant_is_not_audited(self, mocker):
        entry = SimpleNamespace(id=5, tenant_id=99)
        model = mocker.patch("services.advanced_journal_manager.GLJournalEntry")
        model.query.get.return_value = entry
        mocker.patch("utils.gl_tenant.active_tenant_id", return_value=1)
        log_security = mocker.patch("utils.logger.log_security")
        add = mocker.patch("services.advanced_journal_manager.db.session.add")

        AdvancedJournalEntryManager._log_audit(5, "post", None, {"id": 5}, "reason")

        log_security.assert_called_once()
        add.assert_not_called()
