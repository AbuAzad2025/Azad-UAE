"""Real coverage tests for services/logging_core.py.

Targets the audit outbox replay, security/event helpers, error dedup and the
render/health helpers.  The conftest replaces ``log_error`` globally, so the
original classmethods are captured at import time and invoked explicitly where
their real bodies are under test.
"""

from __future__ import annotations

import contextlib
import logging
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from services import logging_core as lc

MODULE = "services.logging_core"
_REAL_LOG_ERROR = lc.LoggingCore.log_error
_REAL_FRONTEND_ERROR = lc.LoggingCore.log_frontend_error
_REAL_PERSIST_ERROR = lc.LoggingCore._persist_error
_REAL_LOG_AUDIT = lc.LoggingCore.log_audit


class _Undefined:
    pass


_Undefined.__name__ = "Undefined"


class _StreamWithBuffer:
    def __init__(self):
        import io

        self.buffer = io.BytesIO()


@pytest.fixture
def logs_dir(tmp_path):
    with patch.object(lc, "_LOGS_DIR", str(tmp_path)):
        yield tmp_path


class TestHelpers:
    def test_ensure_utf8_stream_fallbacks(self):
        stream = _StreamWithBuffer()
        with patch("io.TextIOWrapper", return_value=MagicMock()) as wrapper:
            assert lc._ensure_utf8_stream(stream) is wrapper.return_value
        assert lc._ensure_utf8_stream(object()) is not None

    def test_request_id_with_and_without_context(self, app):
        assert len(lc._get_request_id()) == 36
        with app.test_request_context("/x"):
            from flask import g

            g.request_id = "trace-1"
            assert lc._get_request_id() == "trace-1"
            assert lc._get_request_id() == "trace-1"

    def test_sanitize_dict_nested_and_secret_keys(self):
        result = lc._sanitize_dict(
            {
                "Password": "secret",
                "nested": {"api_key": "k", "safe": "v"},
                "list": [{"token": "t"}, _Undefined(), "plain"],
                "undefined": _Undefined(),
            }
        )
        assert result["Password"] == "***REDACTED***"
        assert result["nested"] == {"api_key": "***REDACTED***", "safe": "v"}
        assert result["list"][0]["token"] == "***REDACTED***"
        assert result["list"][1] is None
        assert result["undefined"] is None
        assert lc._sanitize_dict(["not a dict"]) == {}

    def test_request_context_strips_query_and_reads_user(self, app):
        user = SimpleNamespace(is_authenticated=True, get_id=lambda: "42", username="user", tenant_id=7)
        with (
            app.test_request_context("/api/x?token=SECRET", headers={"User-Agent": "UA", "X-Forwarded-For": "1.2.3.4"}),
            patch("flask_login.current_user", user),
        ):
            ctx = lc._get_request_context()
        # The host comes from the app's SERVER_NAME, which differs between
        # local and CI configs; what matters is that the query string (which
        # can carry tokens) is stripped and the path survives.
        assert ctx["url"].startswith("http://")
        assert ctx["url"].endswith("/api/x")
        assert "token" not in ctx["url"] and "SECRET" not in ctx["url"]
        assert ctx["method"] == "GET"
        assert ctx["ua"] == "UA" and ctx["ip"] == "1.2.3.4"
        assert ctx["user_id"] == 42 and ctx["username"] == "user" and ctx["tenant_id"] == 7

    def test_fingerprint_is_stable_and_message_normalised(self):
        assert lc._make_fingerprint("A", "B", "C", "/x", "  two   spaces ") == lc._make_fingerprint(
            "A", "B", "C", "/x", "two spaces"
        )

    def test_filters_and_formatters(self, app):
        record = logging.LogRecord("n", logging.ERROR, "p", 1, "msg", (), None)
        with app.test_request_context("/x"):
            from flask import g

            g.request_id = "req-1"
            assert lc._RequestIdFilter().filter(record) is True
            assert record.request_id == "req-1"
        assert lc._RequestIdFilter().filter(record) is True
        assert lc._SafeLogRecordFilter().filter(record) is True
        assert record.user == "-" and record.ip == "-"

        with patch.dict(os.environ, {"FLASK_ENV": "development"}):
            assert "ERROR" in lc._ColorFormatter().format(record)
        with patch.dict(os.environ, {"FLASK_ENV": "testing"}):
            assert "msg" in lc._ColorFormatter().format(record)

        record.exc_info = (ValueError, ValueError("boom"), None)
        payload = lc._JsonFormatter().format(record)
        assert '"exception"' in payload and "boom" in payload
        assert lc._JsonFormatter().format(record).startswith("{")

    def test_rate_monitor_and_alerts(self):
        monitor = lc._RateMonitor()
        with patch.object(lc.time, "time", return_value=100.0):
            for _ in range(3):
                monitor.record("TEST")
            assert monitor.count("TEST") == 3
            assert monitor.spike("TEST", threshold=2) is True
            assert monitor.spike("TEST", threshold=4) is False
            monitor._prune([(10.0, 1), (99.0, 2)], 100.0, window=5)
        assert monitor.count("UNSEEN") == 0

        with patch.object(lc.LoggingCore, "_alert_callbacks", [lambda *a: None, MagicMock(side_effect=RuntimeError)]):
            lc.LoggingCore._fire_alert_callbacks("X", "ERROR", "m", 26)

    def test_set_trace_id(self, app):
        lc.LoggingCore.set_trace_id()
        with app.test_request_context("/x", headers={"X-Trace-Id": "t-1"}):
            lc.LoggingCore.set_trace_id()
            from flask import g

            assert g.request_id == "t-1" and g.trace_id == "t-1"


class TestErrorPersistence:
    def test_explicit_context_wins_and_fingerprint_is_recorded(self, app):
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = (12,)
        with (
            patch("extensions.db") as db,
            patch.object(lc.LoggingCore, "_flush_error_outbox"),
            patch.object(lc.LoggingCore, "_find_duplicate", return_value=None) as find,
            patch.object(lc.LoggingCore, "_rate_monitor") as monitor,
        ):
            db.engine.connect.return_value.__enter__.return_value = conn
            row_id = _REAL_PERSIST_ERROR(
                "boom",
                category="BACKEND",
                level="ERROR",
                source="unit",
                url="http://x/api/boom",
                method="POST",
                ip_address="9.9.9.9",
                tenant_id=4,
                user_id=5,
                username="actor",
                request_id="req-1",
                extra={"password": "secret", "fingerprint_key": "key-1"},
            )
        assert row_id == 12
        params = conn.execute.call_args.args[1]
        assert params["tenant_id"] == 4 and params["user_id"] == 5 and params["ip_address"] == "9.9.9.9"
        assert "secret" not in params["request_data"]
        assert find.call_args.args[0]
        monitor.record.assert_called_once_with("BACKEND")

    def test_frontend_fingerprint_uses_key_and_truncates_stack(self):
        with (
            patch.object(lc.LoggingCore, "_flush_error_outbox"),
            patch.object(lc.LoggingCore, "_find_duplicate", return_value=None) as find,
            patch.object(lc.LoggingCore, "_rate_monitor"),
            patch("extensions.db") as db,
        ):
            conn = MagicMock()
            conn.execute.return_value.fetchone.return_value = (1,)
            db.engine.connect.return_value.__enter__.return_value = conn
            _REAL_FRONTEND_ERROR("js boom", stack="x" * 5000, extra={"fingerprint_key": "frontend-key"})
            assert find.call_args.args[0]
            assert len(conn.execute.call_args.args[1]["stack_trace"]) <= lc._MAX_TRACE_LEN

    def test_dedup_bump_and_escalation(self):
        with (
            patch.object(lc.LoggingCore, "_flush_error_outbox"),
            patch.object(lc.LoggingCore, "_find_duplicate", return_value=55),
            patch.object(lc.LoggingCore, "_bump_duplicate", return_value=26) as bump,
            patch.object(lc.LoggingCore, "_fire_alert_callbacks") as alert,
            patch("extensions.db"),
        ):
            assert _REAL_PERSIST_ERROR("again", category="BACKEND", level="ERROR", source="unit") == 55
        assert bump.call_args.args[0] == 55
        alert.assert_called_once()

        with (
            patch.object(lc.LoggingCore, "_flush_error_outbox"),
            patch.object(lc.LoggingCore, "_find_duplicate", return_value=55),
            patch.object(lc.LoggingCore, "_bump_duplicate", return_value=3),
            patch.object(lc.LoggingCore, "_fire_alert_callbacks") as alert,
            patch("extensions.db"),
        ):
            _REAL_PERSIST_ERROR("again", category="BACKEND", level="ERROR", source="unit")
        alert.assert_not_called()

    def test_insert_failure_queues_outbox_and_falls_back(self):
        with (
            patch("extensions.db") as db,
            patch.object(lc.LoggingCore, "_flush_error_outbox"),
            patch.object(lc.LoggingCore, "_find_duplicate", return_value=None),
            patch.object(lc.LoggingCore, "_rate_monitor"),
            patch.object(lc.LoggingCore, "_append_outbox", return_value=True) as append,
            patch.object(lc.LoggingCore, "_fallback_write") as fallback,
        ):
            db.engine.connect.side_effect = RuntimeError("db down")
            result = _REAL_PERSIST_ERROR("boom", category="BACKEND", level="ERROR", source="unit")
        assert result == lc._DELIVERY_QUEUED
        append.assert_called_once()
        assert "queued" in fallback.call_args.args[0]

        with (
            patch("extensions.db") as db,
            patch.object(lc.LoggingCore, "_flush_error_outbox"),
            patch.object(lc.LoggingCore, "_find_duplicate", return_value=None),
            patch.object(lc.LoggingCore, "_rate_monitor"),
            patch.object(lc.LoggingCore, "_append_outbox", return_value=False),
            patch.object(lc.LoggingCore, "_fallback_write") as fallback,
        ):
            db.engine.connect.side_effect = RuntimeError("db down")
            assert (
                _REAL_PERSIST_ERROR("boom", category="BACKEND", level="ERROR", source="unit")
                == lc._DELIVERY_UNAVAILABLE
            )
        assert "outbox-unavailable" in fallback.call_args.args[0]

    def test_find_duplicate_and_bump_duplicate_defensive_paths(self):
        with patch("extensions.db") as db:
            db.engine.connect.side_effect = RuntimeError("no db")
            assert lc.LoggingCore._find_duplicate("fp") is None

        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = None
        with patch("extensions.db") as db:
            db.engine.connect.return_value.__enter__.return_value = conn
            assert lc.LoggingCore._bump_duplicate(1, {"message": "m"}) is None

        conn = MagicMock()
        conn.execute.side_effect = [SimpleNamespace(fetchone=lambda: ("not json",)), RuntimeError("update failed")]
        with (
            patch("extensions.db") as db,
            patch.object(lc.LoggingCore, "_fallback_write") as fallback,
        ):
            db.engine.connect.return_value.__enter__.return_value = conn
            lc.LoggingCore._bump_duplicate(1, {"message": "m"})
        fallback.assert_called_once()

        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = ({"occurrences": "bad", "extra": 1},)
        conn.execute.return_value.fetchone.side_effect = None
        with patch("extensions.db") as db:
            db.engine.connect.return_value.__enter__.return_value = conn
            with contextlib.suppress(Exception):
                lc.LoggingCore._bump_duplicate(1, {"message": "m", "stack_trace": "trace"})

    def test_fallback_write_swallows_stderr_failure(self):
        with patch("sys.stderr.write", side_effect=RuntimeError("closed")):
            lc.LoggingCore._fallback_write("message")


class TestOutbox:
    def test_append_outbox_dedupes_and_handles_missing_file(self, logs_dir):
        payload = {"action": "create", "table_name": "sale"}
        assert lc.LoggingCore._append_outbox("audit", payload) is True
        assert lc.LoggingCore._append_outbox("audit", payload) is True
        assert len((logs_dir / "audit_outbox.jsonl").read_text(encoding="utf-8").splitlines()) == 1

    def test_append_outbox_oserror(self, logs_dir):
        with patch("builtins.open", side_effect=[FileNotFoundError(), OSError("read only")]):
            assert lc.LoggingCore._append_outbox("audit", {"a": 1}) is False

    def test_restore_outbox_merges_and_survives_oserror(self, logs_dir):
        path = logs_dir / "audit_outbox.jsonl"
        path.write_text('{"a": 1}\nnot json\n', encoding="utf-8")
        lc.LoggingCore._restore_outbox(str(path), ['{"a": 1}\n', '{"b": 2}'])
        assert len(path.read_text(encoding="utf-8").splitlines()) == 3
        with patch("builtins.open", side_effect=OSError("nope")):
            lc.LoggingCore._restore_outbox(str(path), ["x"])

    def test_claim_outbox_recovers_stale_claims(self, logs_dir):
        path = logs_dir / "audit_outbox.jsonl"
        claim = path.with_suffix(".jsonl.claimed")
        path.write_text('{"a": 1}\n', encoding="utf-8")
        claim.write_text('{"b": 2}\n', encoding="utf-8")
        assert lc.LoggingCore._claim_outbox(str(path)) == str(claim)
        assert len(claim.read_text(encoding="utf-8").splitlines()) == 2
        assert lc.LoggingCore._claim_outbox(str(logs_dir / "missing.jsonl")) is None
        with patch("builtins.open", side_effect=OSError("nope")):
            lc.LoggingCore._claim_outbox(str(path))

    def test_flush_outbox_success_and_bad_rows(self, logs_dir):
        path = logs_dir / "audit_outbox.jsonl"

        class _Savepoint:
            def __init__(self, fail=False):
                self.fail = fail

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def commit(self):
                if self.fail:
                    raise RuntimeError("bad row")

            def rollback(self):
                pass

        path.write_text(
            '{"action": "create", "created_at": "2026-09-30T00:00:00"}\n'
            '{"action": "update", "created_at": "2026-09-30T00:00:00"}\nbad json\n',
            encoding="utf-8",
        )
        with patch("extensions.db") as db:
            conn = MagicMock()
            conn.begin_nested.side_effect = [_Savepoint(), _Savepoint(fail=True)]
            db.engine.connect.return_value.__enter__.return_value = conn
            lc.LoggingCore._flush_audit_outbox(db=db)
        replayed = path.read_text(encoding="utf-8")
        assert '"action": "update"' in replayed and "bad json" not in replayed

        path.write_text('{"action": "create"}\n', encoding="utf-8")
        with patch("extensions.db") as db:
            db.engine.connect.side_effect = RuntimeError("db down")
            lc.LoggingCore._flush_audit_outbox(db=db)
        assert "action" in path.read_text(encoding="utf-8")


class TestAuditAndSecurity:
    def test_session_has_pending_work(self):
        from utils.db_safety import _txn_depth

        token = _txn_depth.set(1)
        try:
            assert lc.LoggingCore._session_has_pending_work(MagicMock()) is True
        finally:
            _txn_depth.reset(token)

        session = SimpleNamespace(in_transaction=lambda: True, new=[MagicMock()], dirty=set(), deleted=set())
        assert lc.LoggingCore._session_has_pending_work(SimpleNamespace(session=lambda: session)) is True
        session.new = []
        assert lc.LoggingCore._session_has_pending_work(SimpleNamespace(session=lambda: session)) is False
        assert (
            lc.LoggingCore._session_has_pending_work(
                SimpleNamespace(session=lambda: (_ for _ in ()).throw(RuntimeError))
            )
            is False
        )

    def test_audit_context_failure_and_flush_failure_queue_outbox(self):
        with (
            patch.object(lc.LoggingCore, "_flush_audit_outbox"),
            patch.object(lc, "_get_request_context", side_effect=RuntimeError("no ctx")),
            patch.object(lc.LoggingCore, "_fallback_write"),
            patch.object(lc.LoggingCore, "_append_audit_outbox") as append,
        ):
            _REAL_LOG_AUDIT("create", "sale", 1)
        append.assert_called_once()

        session = SimpleNamespace(
            in_transaction=lambda: True,
            new=[MagicMock()],
            dirty=set(),
            deleted=set(),
            add=MagicMock(),
            flush=MagicMock(side_effect=RuntimeError("bad insert")),
            expunge=MagicMock(),
        )
        session_factory = MagicMock(return_value=session)
        session_factory.add = MagicMock()
        session_factory.flush = MagicMock(side_effect=RuntimeError("bad insert"))
        session_factory.expunge = MagicMock()
        db_stub = SimpleNamespace(session=session_factory, engine=MagicMock())
        with (
            patch.object(lc.LoggingCore, "_flush_audit_outbox"),
            patch.object(lc, "_get_request_context", return_value={"tenant_id": 1, "user_id": 2, "ip": "1", "ua": "u"}),
            patch("extensions.db", db_stub),
            patch.object(lc.LoggingCore, "_fallback_write"),
            patch.object(lc.LoggingCore, "_append_audit_outbox") as append,
        ):
            _REAL_LOG_AUDIT("update", "sale", 2)
        append.assert_called_once()
        session_factory.expunge.assert_called_once()

    def test_out_of_band_audit_failure(self):
        with (
            patch.object(lc.LoggingCore, "_flush_audit_outbox"),
            patch.object(
                lc, "_get_request_context", return_value={"tenant_id": None, "user_id": None, "ip": "", "ua": ""}
            ),
            patch("extensions.db") as db,
            patch.object(lc.LoggingCore, "_fallback_write"),
            patch.object(lc.LoggingCore, "_append_audit_outbox") as append,
        ):
            db.engine.connect.side_effect = RuntimeError("db down")
            _REAL_LOG_AUDIT("delete", "sale", 3, out_of_band=True)
        append.assert_called_once()

    def test_security_persistence_and_severity(self):
        with (
            patch("extensions.db") as db,
            patch.object(lc.LoggingCore, "log_error") as error,
        ):
            lc.LoggingCore.log_security("failed_login", "bad password", user="u", ip="1.1.1.1", severity="critical")
            error.assert_called_once()
            assert error.call_args.kwargs["level"] == "CRITICAL"

        with patch("extensions.db") as db:
            db.session.add = MagicMock(side_effect=RuntimeError("no table"))
            with pytest.raises(RuntimeError):
                lc.LoggingCore.log_security("failed_login", "bad password")

    def test_event_helpers_map_severity_to_level(self):
        with patch.object(lc.LoggingCore, "log_error", return_value=1) as log:
            lc.LoggingCore.log_security_event("csrf", "failed", severity="high")
            assert log.call_args.kwargs["category"] == "SECURITY"
            assert log.call_args.kwargs["level"] == "ERROR"
            lc.LoggingCore.log_financial_event("mismatch", "bad", severity="critical")
            assert log.call_args.kwargs["category"] == "FINANCIAL" and log.call_args.kwargs["level"] == "CRITICAL"
            lc.LoggingCore.log_database_event("missing", "bad", severity="low")
            assert log.call_args.kwargs["category"] == "DATABASE" and log.call_args.kwargs["level"] == "WARNING"
            lc.LoggingCore.log_migration_event("drift", "bad", severity="high")
            assert "MIGRATION.drift" in log.call_args.kwargs["message"]


class TestHealthAndHelpers:
    def test_health_status_variants(self):
        assert lc.LoggingCore._derive_health_status({}) == "unknown"
        assert lc.LoggingCore._derive_health_status({"a": {"healthy": False}}) == "unhealthy"
        assert lc.LoggingCore._derive_health_status({"a": {"status": "warning"}}) == "warning"
        assert lc.LoggingCore._derive_health_status({"a": {"healthy": True}}) == "healthy"

    def test_db_and_disk_checks(self):
        with patch("extensions.db") as db:
            assert lc.LoggingCore._check_db()["healthy"] is True
            db.session.execute.side_effect = RuntimeError("no db")
            assert lc.LoggingCore._check_db()["healthy"] is False

        with patch("shutil.disk_usage", return_value=(1000, 950, 50)):
            result = lc.LoggingCore._check_disk()
            assert result["healthy"] is False and result["percent"] == 95.0
        with patch("shutil.disk_usage", side_effect=RuntimeError("no disk")):
            assert lc.LoggingCore._check_disk() == {"healthy": True, "error": "unavailable"}

    def test_perf_helpers_and_slow_query(self):
        with patch.object(lc.logger, "warning") as warn, patch.object(lc.logger, "debug") as debug:
            lc.LoggingCore._log_perf("slow", 1200)
            lc.LoggingCore._log_perf("ok", 30)
            lc.LoggingCore._log_perf("fast", 1)
        assert warn.call_count == 1 and debug.call_count == 1

        lc.LoggingCore.log_slow_query("SELECT 1", 0.2)
        lc.LoggingCore.log_slow_query("SELECT 1", 0.01)

        @lc.LoggingCore.monitor_endpoint
        def boom():
            raise RuntimeError("x")

        with patch.object(lc.LoggingCore, "_log_perf") as perf:
            with pytest.raises(RuntimeError):
                boom()
        assert "(ERROR)" in perf.call_args.args[0]

    def test_activity_and_metrics_guards(self):
        assert lc.LoggingCore._is_sensitive_table(" users ") is True
        assert lc.LoggingCore._is_sensitive_table("sales") is False
        assert lc.LoggingCore._resolve_table_name("") is None
        assert lc.LoggingCore._resolve_table_name("bad-name") is None
        with patch("extensions.db") as db, patch("sqlalchemy.inspect") as inspect:
            inspect.return_value.get_table_names.return_value = ["Sales", "sales"]
            assert lc.LoggingCore._resolve_table_name("sales") == "sales"

        with (
            patch("sqlalchemy.inspect") as inspect,
            patch("extensions.db") as db,
            patch.object(lc.LoggingCore, "log_audit"),
            patch("utils.safe_sql.count_query", return_value=__import__("sqlalchemy").text("SELECT 1")),
        ):
            inspect.return_value.get_table_names.return_value = ["sales", "users"]
            db.session.execute.return_value.scalar.return_value = 4
            stats, restricted = lc.LoggingCore.get_db_stats_context()
        assert stats["sales"] == 4 and restricted == 1

    def test_login_tracking_and_cleanup(self):
        user = SimpleNamespace(login_attempts=4, locked_until=None, last_login=None)
        with (
            patch("models.User") as user_cls,
            patch("extensions.db") as db,
        ):
            user_cls.query.filter_by.return_value.first.return_value = user
            lc.LoggingCore.track_login_attempt("u", False, "1.1.1.1")
            assert user.login_attempts == 5 and user.locked_until is not None
            lc.LoggingCore.track_login_attempt("u", True, "1.1.1.1")
            assert user.login_attempts == 0
            db.session.flush.side_effect = RuntimeError("no flush")
            with pytest.raises(RuntimeError):
                lc.LoggingCore.track_login_attempt("u", True, "1.1.1.1")

        with patch("shutil.disk_usage", return_value=(1000, 900, 100)), patch("extensions.db") as db:
            conn = MagicMock()
            conn.execute.return_value.rowcount = 2
            db.engine.connect.return_value.__enter__.return_value = conn
            results = lc.LoggingCore.auto_cleanup()
        assert results["error_audit_logs"] == 2 and results["audit_logs"] == 2

        app = MagicMock()
        app.extensions = {"logging_cleanup_scheduled": True}
        lc.LoggingCore.schedule_cleanup(app, skip_if_scheduled=True)
        app.logger.info.assert_called_once()


class TestRemainingLoggingBranches:
    def test_ensure_logs_dir_creates_missing_directory(self):
        with patch.object(lc.os.path, "exists", return_value=False), patch.object(lc.os, "makedirs") as makedirs:
            lc.LoggingCore._ensure_logs_dir()
        makedirs.assert_called_once_with(lc._LOGS_DIR)

    def test_request_hooks_timing_branches(self, app):
        hooks = {}
        mock_app = MagicMock()
        mock_app.before_request.side_effect = lambda fn: hooks.setdefault("before", fn)
        mock_app.after_request.side_effect = lambda fn: hooks.setdefault("after", fn)
        lc.LoggingCore._register_request_hooks(mock_app)

        with app.test_request_context("/x"):
            from flask import g

            hooks["before"]()
            start = g.request_start_time
            hooks["before"]()
            assert g.request_start_time == start
            g.request_start_time = lc.time.time() - 2
            hooks["after"](SimpleNamespace(status_code=200))
            g.request_start_time = lc.time.time() - 0.6
            hooks["after"](SimpleNamespace(status_code=200))
            g.request_start_time = None
            assert hooks["after"](SimpleNamespace(status_code=200)) is not None

    def test_log_error_accepts_stack_trace_without_exception(self):
        with (
            patch.object(lc.LoggingCore, "_persist_error", return_value=1) as persist,
            patch.object(lc.logger, "error"),
        ):
            _REAL_LOG_ERROR("forwarded", stack_trace="trace" * 2000)
        assert len(persist.call_args.kwargs["stack_trace"]) <= lc._MAX_TRACE_LEN

    def test_bump_duplicate_non_dict_request_data(self):
        conn = MagicMock()
        conn.execute.side_effect = [
            SimpleNamespace(fetchone=lambda: ("not a dict",)),
            SimpleNamespace(fetchone=lambda: (3,)),
        ]
        with patch("extensions.db") as db:
            db.engine.connect.return_value.__enter__.return_value = conn
            assert lc.LoggingCore._bump_duplicate(1, {"message": "m"}) == 3

    def test_export_error_logs_all_branches(self):
        log = MagicMock()
        log.to_dict.return_value = {"id": 1, "stack_trace": "x" * 700}
        log.id = 1
        log.level = "ERROR"
        log.category = "BACKEND"
        log.source = "unit"
        log.created_at = datetime(2026, 9, 30, tzinfo=UTC)
        log.username = "actor"
        log.user_id = 2
        log.tenant_id = 1
        log.request_id = "req"
        log.message = "boom"
        q = MagicMock()
        q.filter_by.return_value = q
        q.filter.return_value = q
        q.order_by.return_value = q
        q.all.return_value = [log]
        with (
            patch("models.error_audit_log.ErrorAuditLog") as model,
            patch("extensions.db.or_", side_effect=lambda *args: args[0]),
        ):
            model.query = q
            data, mime, name = lc.LoggingCore.export_error_logs(
                category="BACKEND",
                level="ERROR",
                is_resolved="1",
                source="unit",
                from_date="bad",
                to_date="bad",
                search="boom",
            )
        assert mime == "application/json" and name.endswith(".json")
        assert "... [TRUNCATED]" in data
        assert lc.LoggingCore._last_export_count == 1

        with patch("models.error_audit_log.ErrorAuditLog") as model:
            model.query = q
            data, mime, name = lc.LoggingCore.export_error_logs(fmt="txt")
        assert mime.startswith("text/plain") and b"boom" in data

    def test_mark_resolved_and_clear_all(self):
        from models.error_audit_log import ErrorAuditLog

        query = MagicMock()
        query.filter_by.return_value.first.return_value = None
        with patch.object(ErrorAuditLog, "query", query):
            assert lc.LoggingCore.mark_error_resolved(1, 2) is False
            row = MagicMock()
            query.filter_by.return_value.first.return_value = row
            assert lc.LoggingCore.mark_error_resolved(1, 2, "note") is True
            assert row.is_resolved is True and row.resolved_by == 2

        query2 = MagicMock()
        query2.filter.return_value = query2
        query2.with_entities.return_value.limit.return_value.all.return_value = [(1,)]
        query2.delete.return_value = 3
        with (
            patch.object(ErrorAuditLog, "query", query2),
            patch.object(lc.LoggingCore, "log_audit") as audit,
        ):
            assert lc.LoggingCore.clear_all_error_logs(cutoff=datetime(2026, 1, 1), actor_id=2) == 3
        audit.assert_called_once()
        assert audit.call_args.kwargs["changes"]["deleted"] == 3

    def test_outbox_restore_and_claim_oserrors(self, logs_dir):
        from unittest.mock import mock_open

        path = logs_dir / "audit_outbox.jsonl"
        handle = mock_open(read_data='{"a": 1}\n').return_value
        with (
            patch("builtins.open", side_effect=[handle, OSError("cannot write")]),
            patch.object(lc.os, "remove") as remove,
        ):
            lc.LoggingCore._restore_outbox(str(path), [])
        remove.assert_called_once()

        path.write_text('{"a": 1}\n', encoding="utf-8")
        with patch.object(lc.os, "replace", side_effect=OSError("cannot claim")):
            assert lc.LoggingCore._claim_outbox(str(path)) is None

        assert lc.LoggingCore._audit_outbox_path().endswith("audit_outbox.jsonl")

    def test_flush_outbox_empty_and_all_invalid(self, logs_dir):
        path = logs_dir / "audit_outbox.jsonl"
        claim = path.with_suffix(".jsonl.claimed")
        path.write_text("", encoding="utf-8")
        with patch("extensions.db") as db:
            db.engine.connect.side_effect = AssertionError("no connection expected")
            lc.LoggingCore._flush_audit_outbox(db=db)
        assert not claim.exists()

        path.write_text("bad json\n", encoding="utf-8")
        with patch("extensions.db") as db:
            db.engine.connect.side_effect = AssertionError("no connection expected")
            lc.LoggingCore._flush_audit_outbox(db=db)

    def test_cpu_check_import_error(self):
        import sys

        with patch.dict(sys.modules, {"psutil": None}):
            assert lc.LoggingCore._check_cpu() == {"healthy": True, "error": "psutil not available"}

    def test_activity_context_branches(self):
        from models import AuditLog, Sale, User

        audits = MagicMock()
        audits.filter.return_value = audits
        audits.order_by.return_value.limit.return_value.all.return_value = [MagicMock()]
        users = MagicMock()
        users.filter.return_value = users
        users.all.return_value = [MagicMock()]
        sales = MagicMock()
        sales.filter.return_value = sales
        sales.count.return_value = 2
        sales.order_by.return_value.limit.return_value.all.return_value = [MagicMock(), MagicMock()]
        with (
            patch.object(AuditLog, "query", audits),
            patch.object(User, "query", users),
            patch.object(Sale, "query", sales),
        ):
            # Platform-wide (tenant_id=None) still reports real sales: the
            # owner tile must not be pinned at zero by an empty list branch.
            platform_ctx = lc.LoggingCore.get_activity_context(None)
            assert len(platform_ctx["recent_sales"]) == 2
            assert platform_ctx["stats"]["today_sales"] == 2
            ctx = lc.LoggingCore.get_activity_context(1, branch_id=3)
            assert ctx["stats"]["today_sales"] == 2 and ctx["stats"]["active_now"] == 1
            assert sales.filter.call_count >= 2

    def test_performance_metrics_data_reads_file(self):
        from unittest.mock import mock_open

        opened = mock_open(read_data="slow query 1\nfast query\n")
        with patch.object(lc.os.path, "exists", return_value=True), patch("builtins.open", opened):
            assert lc.LoggingCore.get_performance_metrics_data()["slow_queries_count"] == 1

    def test_performance_metrics_data_parses_slow_requests(self):
        from unittest.mock import mock_open

        payload = (
            "[2026-12-11 22:41:10] PERF - SLOW REQUEST: GET /owner/system-stats -> 200 (9819ms)\n"
            "[2026-12-11 22:41:11] PERF - REQUEST: GET /owner/dashboard -> 200 (100ms)\n"
            "SLOW QUERY legacy line\n"
        )
        opened = mock_open(read_data=payload)
        with patch.object(lc.os.path, "exists", return_value=True), patch("builtins.open", opened):
            data = lc.LoggingCore.get_performance_metrics_data()
        assert data["slow_queries_count"] == 2
        parsed, legacy = data["slow_requests"]
        assert parsed["method"] == "GET"
        assert parsed["path"] == "/owner/system-stats"
        assert parsed["status"] == "200"
        assert parsed["duration_ms"] == 9819
        assert parsed["timestamp"] == "2026-12-11 22:41:10"
        assert legacy["raw"] == "SLOW QUERY legacy line"
        assert legacy["duration_ms"] is None
