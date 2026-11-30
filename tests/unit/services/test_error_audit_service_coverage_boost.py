"""Real coverage tests for services/error_audit_service.py.

Targets sanitization/message helpers, the delivery-status fallback, the
resolution-with-status wrapper, the failed-insert recovery, the non-PostgreSQL
dedup path, malformed occurrence history, and header redaction.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from services import error_audit_service as eas
from services.error_audit_service import ErrorAuditService


class _FakeConnCtx:
    """Minimal stand-in for db.engine.connect() context manager."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


class TestMessageAndHistoryHelpers:
    def test_safe_message_hides_traceback_text(self):
        message = ErrorAuditService._safe_message(
            'Traceback (most recent call last)\n  File "app.py"', None, "frontend.browser"
        )
        assert message == "Error in frontend.browser (details in stack trace)"

    def test_append_occurrence_repairs_bad_overflow_counter(self):
        data = {"occurrence_overflow": "not-an-int"}
        out = ErrorAuditService._append_occurrence(data, {"message": "boom"})
        assert out["occurrence_overflow"] == 0
        assert len(out["occurrences"]) == 1

    def test_sanitize_dict_redacts_sensitive_headers(self):
        out = ErrorAuditService._sanitize_dict(
            {
                "Authorization": "Bearer abc",
                "cookie": "session=1",
                "X-CSRF-Token": "token",
                "X-Requested-With": "XMLHttpRequest",
                "password": "s3cret",
            }
        )
        for key in ("Authorization", "cookie", "X-CSRF-Token", "X-Requested-With", "password"):
            assert out[key] == "***REDACTED***"

    def test_contains_secret_value_ignores_non_strings(self):
        assert ErrorAuditService._contains_secret_value(12345) is False
        assert ErrorAuditService._contains_secret_value(None) is False


class TestDeliveryStatus:
    def test_log_with_status_reports_fallback_when_no_status_was_set(self, mocker):
        mocker.patch.object(ErrorAuditService, "log", return_value=42)
        delivery = ErrorAuditService.log_with_status("boom")
        assert delivery.log_id == 42
        assert delivery.status == "persisted"

    def test_log_with_status_reports_failure(self, mocker):
        mocker.patch.object(ErrorAuditService, "log", return_value=None)
        delivery = ErrorAuditService.log_with_status("boom")
        assert delivery.log_id is None
        assert delivery.status == "failed"

    def test_mark_resolved_with_status_success(self, mocker):
        mocker.patch.object(ErrorAuditService, "mark_resolved", return_value=True)
        delivery = ErrorAuditService.mark_resolved_with_status(7, 9, note="done")
        assert delivery.log_id == 7
        assert delivery.status == "resolved"

    def test_mark_resolved_with_status_failure(self, mocker):
        mocker.patch.object(ErrorAuditService, "mark_resolved", return_value=False)
        delivery = ErrorAuditService.mark_resolved_with_status(7, 9)
        assert delivery.log_id is None
        assert delivery.status == "failed"


class TestExportPayloadTextBranch:
    def test_text_export_without_optional_fields(self, mocker):
        log = SimpleNamespace(
            id=1,
            level="ERROR",
            category="BACKEND",
            source="api",
            created_at=None,
            url=None,
            user_id=None,
            tenant_id=None,
            is_resolved=False,
            message="boom",
            stack_trace=None,
            request_data=None,
        )
        query = MagicMock()
        query.all.return_value = [log]
        mocker.patch.object(ErrorAuditService, "get_logs_query", return_value=query)

        payload, mime, name = ErrorAuditService.get_export_payload("", "", "", "txt")

        assert "boom" in payload.decode("utf-8")
        assert mime.startswith("text/plain")
        assert name == "error_audit_logs.txt"


class TestCallerTransactionIsolation:
    def test_log_never_ends_the_callers_db_session(self, db_session):
        """Error-audit writes live on their own engine connection; they must
        never commit or roll back the business transaction in db.session.
        """
        from unittest.mock import patch

        from extensions import db

        with (
            patch.object(db.session, "commit") as commit,
            patch.object(db.session, "rollback") as rollback,
        ):
            row_id = ErrorAuditService.log("txn-isolation", category="TXN", source="test")

        assert row_id is not None
        commit.assert_not_called()
        rollback.assert_not_called()

    def test_cleanup_failures_are_logged_with_traceback(self, mocker):
        """A broken cleanup on the isolated connection is visible, not silent."""
        eas._LEASE.set(None)
        conn = MagicMock()
        conn.rollback.side_effect = RuntimeError("rollback down")
        ctx = _FakeConnCtx(conn)
        lease = eas._DedupLease(conn=conn, ctx=ctx, fingerprint="fp", dup_id=None)
        eas._LEASE.set(lease)
        warning = mocker.patch.object(eas.logger, "warning")

        ErrorAuditService._release_lease()

        assert eas._LEASE.get() is None
        assert warning.called
        assert any(call.kwargs.get("exc_info") is True for call in warning.call_args_list)


class TestPersistenceFailurePaths:
    def test_failed_insert_rolls_back_and_reports_failed(self, mocker):
        eas._LEASE.set(None)
        conn = MagicMock()
        conn.execute.side_effect = RuntimeError("insert down")
        mock_db = mocker.patch("services.error_audit_service.db")
        mock_db.engine.connect.return_value = _FakeConnCtx(conn)
        mocker.patch.object(ErrorAuditService, "_find_duplicate", return_value=None)
        mocker.patch("sys.stderr")

        row_id = ErrorAuditService._persist("boom", category="BACKEND", level="ERROR", source="api")

        assert row_id is None
        conn.rollback.assert_called()
        delivery = eas._DELIVERY.get()
        assert delivery.status == "failed"
        assert "insert down" in delivery.detail

    def test_find_duplicate_without_postgres_advisory_lock(self, mocker):
        eas._LEASE.set(None)
        conn = MagicMock()
        conn.execute.return_value = MagicMock(fetchone=MagicMock(return_value=None))
        engine = MagicMock()
        engine.dialect = SimpleNamespace(name="sqlite")
        engine.connect.return_value = _FakeConnCtx(conn)
        mock_db = mocker.patch("services.error_audit_service.db")
        mock_db.engine = engine

        assert ErrorAuditService._find_duplicate("fingerprint") is None
        conn.execute.assert_called_once()

    def test_bump_duplicate_with_invalid_json_history(self, mocker):
        eas._LEASE.set(None)
        conn = MagicMock()
        conn.execute.return_value = MagicMock(fetchone=MagicMock(return_value=("not-json",)))
        mock_db = mocker.patch("services.error_audit_service.db")
        mock_db.engine.connect.return_value = _FakeConnCtx(conn)

        assert ErrorAuditService._bump_duplicate(7, "boom", None) is True
        conn.commit.assert_called_once()

    def test_bump_duplicate_with_non_dict_json_history(self, mocker):
        eas._LEASE.set(None)
        conn = MagicMock()
        conn.execute.return_value = MagicMock(fetchone=MagicMock(return_value=("[1, 2]",)))
        mock_db = mocker.patch("services.error_audit_service.db")
        mock_db.engine.connect.return_value = _FakeConnCtx(conn)

        assert ErrorAuditService._bump_duplicate(7, "boom", None) is True
        conn.commit.assert_called_once()

    def test_append_occurrence_replaces_non_list_history(self):
        data = {"occurrences": "bad"}
        out = ErrorAuditService._append_occurrence(data, {"message": "boom"})
        assert out["occurrences"] == [{"message": "boom"}]
