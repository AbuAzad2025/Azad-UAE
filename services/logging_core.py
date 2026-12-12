"""
LoggingCore — Unified Logging, Monitoring & Audit System.

Consolidates:
  - File-based rotating logs (from enhanced_logging.py, monitoring.py, logging_setup.py)
  - Database error audit with dedup (from error_audit_service.py, error_audit_log.py)
  - Business audit logging (from audit_service.py, helpers.create_audit_log)
  - Security logging (from enhanced_logging.SecurityLogger, advanced_audit.py)
  - Performance monitoring (from monitoring.py, performance_tracker.py)
  - Health checks (from monitoring.py, monitoring_service.py)
  - Auto-cleanup for old records

Usage:
    from services.logging_core import LoggingCore
    LoggingCore.setup(app)
    LoggingCore.log_error(category="BACKEND", level="ERROR", message="...", exception=exc)
    LoggingCore.log_frontend_error(message="...", ...)
    LoggingCore.log_audit(action="create", table_name="sale", record_id=123, changes={...})
    LoggingCore.log_security(event_type="failed_login", message="...", ...)
    LoggingCore.health_check()
    LoggingCore.auto_cleanup()
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import os
import re
import sys
import time
import traceback
import uuid
from datetime import UTC, datetime, timedelta
from functools import wraps
from logging.handlers import RotatingFileHandler
from typing import Any
from urllib.parse import urlparse

from flask import current_app, g, has_request_context
from flask_babel import gettext

try:
    from colorama import Fore, Style
    from colorama import init as colorama_init

    colorama_init(autoreset=True)
except ImportError:
    colorama_init = None

    class _Fore:
        BLUE = CYAN = GREEN = YELLOW = RED = MAGENTA = WHITE = ""

    class _Style:
        BRIGHT = RESET_ALL = ""

    Fore, Style = _Fore(), _Style()

logger = logging.getLogger(__name__)

# ── Constants ───────────────────────────────────────────────────
_MAX_MESSAGE_LEN = 4000
_MAX_TRACE_LEN = 4000
_MAX_URL_LEN = 500
_MAX_UA_LEN = 255
_DEDUP_WINDOW_MINUTES = 10
# The readers use <repo>/logs; the handlers must write there too. A bare
# relative "logs" silently followed the process CWD and the performance page
# read an empty file while records were written somewhere else.
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(str(__file__)), os.pardir))
_LOGS_DIR = os.path.join(_REPO_ROOT, "logs")
_ERROR_RETAIN_DAYS = 90
_AUDIT_RETAIN_DAYS = 180
_LOGIN_RETAIN_DAYS = 90
_PERF_THRESHOLD_WARN_MS = 1000
_PERF_THRESHOLD_INFO_MS = 500
_SLOW_QUERY_THRESHOLD_S = 0.1
# Delivery states returned by _persist_error when the row could not be written
# immediately. They are statuses, not row ids: callers must never report them
# as a database id. The durable outbox is replayed by the next write.
_DELIVERY_QUEUED = "queued"
_DELIVERY_UNAVAILABLE = "outbox-unavailable"
_DeliveryResult = int | str  # a real row id, or a delivery status when queued
_AUDIT_OUTBOX_KIND = "audit"
_ERROR_OUTBOX_KIND = "error"

_SECRET_KEYS = frozenset(
    {
        "password",
        "password_hash",
        "password_confirmation",
        "current_password",
        "new_password",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "api_secret",
        "secret",
        "secret_key",
        "expiry",
        "card",
        "holder",
        "exp_month",
        "exp_year",
        "csrf_token",
        "auth_token",
        "session_token",
        "credit_card",
        "cvv",
        "cvc",
        "card_number",
        "bank_account",
        "iban",
        "passport",
        "national_id",
        "emirates_id",
        "identity",
        "id_number",
        "mobile",
        "phone_number",
        "landline",
        "whatsapp",
        "tax_number",
        "vat_number",
        "cr_number",
        "license_number",
        "bank_name",
        "bank_branch",
        "swift_code",
        "routing_number",
    }
)

# ── Rate monitoring ─────────────────────────────────────────────
_ERROR_RATE_WINDOW_MINUTES = 5
_ERROR_RATE_ALERT_THRESHOLD = 20
_DEDUP_ESCALATION_THRESHOLD = 25
_DISK_WARN_PERCENT = 85
# Kept for callers/tests that still reference it. The request path no longer
# sleeps or retries: a failed write is queued once instead (T-19).
_DB_RETRY_MAX_SECONDS = 8.0

_AUDIT_ACTION_DISPLAY = {
    "create": {"ar": gettext("إضافة"), "en": "Create"},
    "update": {"ar": gettext("تعديل"), "en": "Update"},
    "delete": {"ar": gettext("حذف"), "en": "Delete"},
    "login": {"ar": gettext("تسجيل دخول"), "en": "Login"},
    "logout": {"ar": gettext("تسجيل خروج"), "en": "Logout"},
    "view": {"ar": gettext("عرض"), "en": "View"},
    "export": {"ar": gettext("تصدير"), "en": "Export"},
    "print": {"ar": gettext("طباعة"), "en": "Print"},
}

_CATEGORIES = frozenset(
    {
        "BACKEND",
        "DATABASE",
        "FRONTEND",
        "SYSTEM_INIT",
        "API",
        "SECURITY",
        "RATE_LIMIT",
        "ACCOUNTING",
        "PRINTING",
        "REPORTS",
        "STATIC",
        "WARNING",
        "HARDWARE_WARN",
        "SOFTWARE_EXCEPTION",
        "SALES",
        "PURCHASES",
        "INVENTORY",
        "WAREHOUSE",
        "PAYMENTS",
        "HR",
        "CRM",
        "POS",
        "ECOMMERCE",
    }
)

_FRONTEND_ALLOWED_TYPES = frozenset(
    {
        "runtime",
        "promise",
        "resource",
        "fetch",
        "fetch_slow",
        "ajax",
        "api",
        "api_slow",
        "concurrency",
        "longtask",
        "layout",
        "theme",
    }
)

# ── Helpers ──────────────────────────────────────────────────────


def _ensure_utf8_stream(stream):
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
            return stream
        except Exception:
            logger.debug("Failed to reconfigure stream encoding to utf-8", exc_info=True)
    if hasattr(stream, "buffer"):
        try:
            return io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace")
        except Exception:
            logger.debug("Failed to wrap stream buffer with utf-8 TextIOWrapper", exc_info=True)
    return stream


def _get_request_id() -> str:
    if has_request_context():
        rid = getattr(g, "request_id", None)
        if rid:
            return str(rid)
        rid = str(uuid.uuid4())
        g.request_id = rid
        return rid
    return str(uuid.uuid4())


def _sanitize_dict(data: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    clean: dict[str, Any] = {}
    for key, value in data.items():
        k_lower = str(key).lower()
        if any(sk in k_lower for sk in _SECRET_KEYS):
            clean[key] = "***REDACTED***"
            continue
        try:
            tname = type(value).__name__
        except Exception:
            tname = ""
        if tname == "Undefined":
            clean[key] = None
            continue
        if isinstance(value, dict):
            clean[key] = _sanitize_dict(value)
            continue
        if isinstance(value, list):
            clean[key] = [
                (_sanitize_dict(v) if isinstance(v, dict) else (None if type(v).__name__ == "Undefined" else v))
                for v in value
            ]
            continue
        clean[key] = value
    return clean


def _get_request_context() -> dict[str, Any]:
    from flask import request

    ctx: dict[str, Any] = {
        "url": None,
        "method": None,
        "ip": None,
        "ua": None,
        "user_id": None,
        "username": None,
        "tenant_id": None,
    }
    if has_request_context() and request:
        # Never persist query strings: tokens/session secrets ride in URLs.
        ctx["url"] = urlparse(request.url)._replace(query="", fragment="").geturl()[:_MAX_URL_LEN]
        ctx["method"] = request.method
        ctx["ua"] = request.headers.get("User-Agent", "")[:_MAX_UA_LEN]
        ctx["ip"] = request.headers.get("X-Forwarded-For", request.remote_addr) or ""
        try:
            from flask_login import current_user

            if getattr(current_user, "is_authenticated", False):
                ctx["user_id"] = int(current_user.get_id())
                ctx["username"] = getattr(current_user, "username", None) or getattr(current_user, "email", None)
                ctx["tenant_id"] = getattr(current_user, "tenant_id", None)
        except Exception:
            logger.debug("Failed to resolve current user for request context", exc_info=True)
    return ctx


def _make_fingerprint(category: str, exc_type: str, source: str, endpoint: str, message: str = "") -> str:
    message_key = " ".join((message or "").split())[:160]
    raw = f"{category}::{exc_type}::{source}::{endpoint}::{message_key}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# ── Formatters & Filters ─────────────────────────────────────────


class _RequestIdFilter(logging.Filter):
    def filter(self, record):
        record.request_id = getattr(g, "request_id", "-") if has_request_context() else "-"
        return True


class _SafeLogRecordFilter(logging.Filter):
    DEFAULTS = {"user": "-", "ip": "-", "tenant": "-", "request_id": "-"}

    def filter(self, record):
        for field, default in self.DEFAULTS.items():
            if not hasattr(record, field):
                setattr(record, field, default)
        return True


class _ColorFormatter(logging.Formatter):
    COLORS = {
        "DEBUG": Fore.CYAN + Style.BRIGHT,
        "INFO": Fore.WHITE + Style.BRIGHT,
        "WARNING": Fore.YELLOW + Style.BRIGHT,
        "ERROR": Fore.RED + Style.BRIGHT,
        "CRITICAL": Fore.MAGENTA + Style.BRIGHT,
    }

    def format(self, record: logging.LogRecord) -> str:
        use_colors = os.environ.get("FLASK_ENV", "development") == "development"
        color = self.COLORS.get(record.levelname, "") if use_colors else ""
        reset = Style.RESET_ALL if use_colors else ""
        req_id = getattr(record, "request_id", "-")
        ts = self.formatTime(record, "%Y-%m-%d %H:%M:%S")
        msg = f"[{ts}] {color}{record.levelname:8s}{reset} [{req_id}] {record.name}: {record.getMessage()}"
        if record.exc_info:
            msg += "\n" + self.formatException(record.exc_info)
        try:
            encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
            msg = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        except Exception:
            msg = msg.encode("ascii", errors="replace").decode("ascii")
        return msg


class _JsonFormatter(logging.Formatter):
    """JSON-structured formatter for log-aggregator pipelines (ELK, Datadog, etc.).

    Activated via LOG_FORMAT=json in app config.
    """

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "module": record.module,
            "line": record.lineno,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
            "tenant": getattr(record, "tenant", "-"),
            "user": getattr(record, "user", "-"),
            "ip": getattr(record, "ip", "-"),
        }
        if record.exc_info and record.exc_info[1]:
            entry["exception"] = {
                "type": type(record.exc_info[1]).__name__,
                "traceback": self.formatException(record.exc_info),
            }
        return json.dumps(entry, ensure_ascii=False, default=str)


# ── Rate monitor — shared mutable state ─────────────────────────
class _RateMonitor:
    """Thread-safe counter buckets for error-rate monitoring."""

    def __init__(self) -> None:
        self._lock = __import__("threading").Lock()
        self._buckets: dict[str, list[tuple[float, int]]] = {}

    def record(self, category: str):
        now = time.time()
        with self._lock:
            bucket = self._buckets.setdefault(category, [])
            bucket.append((now, 1))
            self._prune(bucket, now)

    def count(self, category: str, window_seconds: int = 300) -> int:
        now = time.time()
        with self._lock:
            bucket = self._buckets.get(category, [])
            self._prune(bucket, now)
            return sum(c for ts, c in bucket)

    @staticmethod
    def _prune(bucket: list, now: float, window: int = 300):
        cutoff = now - window
        while bucket and bucket[0][0] < cutoff:
            bucket.pop(0)

    def spike(
        self,
        category: str,
        threshold: int = _ERROR_RATE_ALERT_THRESHOLD,
        window: int = 300,
    ) -> bool:
        return self.count(category, window) >= threshold


#  LoggingCore — the unified service


class LoggingCore:
    """Single entry point for all logging, monitoring and audit operations."""

    # ── Instance state ────────────────────────────────────────────
    _handlers: dict[str, logging.Handler] = {}
    _initialized = False
    _slow_query_listener_registered = False
    _alert_callbacks: list = []
    _rate_monitor = _RateMonitor()
    _json_mode = False
    _last_export_count = 0

    @classmethod
    def setup(cls, app) -> None:
        """Configure all loggers once at application startup.

        Replaces:
          - utils/logging_setup.py → setup_logging()
          - utils/enhanced_logging.py → setup_enhanced_logging()
          - utils/monitoring.py → setup_advanced_logging()
        """
        if cls._initialized:
            app.logger.warning("LoggingCore.setup() called more than once — skipping")
            return

        cls._ensure_logs_dir()
        cls._setup_console_logging(app)
        cls._setup_file_handlers(app)

        cls._json_mode = app.config.get("LOG_FORMAT", "").lower() == "json"
        if cls._json_mode:
            cls._setup_json_logging(app)

        cls._register_request_hooks(app)
        cls._register_teardown(app)
        cls._capture_warnings(app)
        cls._run_self_diagnostics(app)

        cls._initialized = True
        app.logger.info("=" * 60)
        app.logger.info("[OK] LoggingCore initialized successfully")
        app.logger.info("=" * 60)
        app.logger.info("[OK] Warnings capture active")
        if cls._alert_callbacks:
            app.logger.info("[OK] %d alert callback(s) registered", len(cls._alert_callbacks))
        app.logger.info("=" * 60)

    @classmethod
    def _ensure_logs_dir(cls):
        if not os.path.exists(_LOGS_DIR):
            os.makedirs(_LOGS_DIR)

    @classmethod
    def _setup_console_logging(cls, app):
        """Console handler with colors and request_id filter."""
        utf8_stdout = _ensure_utf8_stream(sys.stdout)
        utf8_stderr = _ensure_utf8_stream(sys.stderr)

        level_name = app.config.get("LOG_LEVEL", "INFO").upper()
        level = getattr(logging, level_name, logging.INFO)

        stdout_handler = logging.StreamHandler(utf8_stdout)
        stdout_handler.setLevel(level)
        stdout_handler.addFilter(_RequestIdFilter())
        stdout_handler.setFormatter(_ColorFormatter())

        stderr_handler = logging.StreamHandler(utf8_stderr)
        stderr_handler.setLevel(logging.ERROR)
        stderr_handler.addFilter(_RequestIdFilter())
        stderr_handler.setFormatter(_ColorFormatter())

        for log in (app.logger, logging.getLogger()):
            log.handlers.clear()
            log.setLevel(level)
            log.addHandler(stdout_handler)
            log.addHandler(stderr_handler)
            log.propagate = False

        logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
        werkzeug_log = logging.getLogger("werkzeug")
        werkzeug_log.setLevel(logging.INFO)
        werkzeug_log.handlers.clear()
        werkzeug_log.propagate = True

    @classmethod
    def _setup_file_handlers(cls, app) -> None:
        """Rotating file handlers for app, errors, security logs."""
        app.config.get("LOG_LEVEL", "INFO").upper()
        max_bytes = app.config.get("LOG_MAX_BYTES", 10 * 1024 * 1024)
        backup_count = app.config.get("LOG_BACKUP_COUNT", 5)

        configs: list[dict[str, Any]] = [
            {
                "name": "app",
                "file": os.path.join(_LOGS_DIR, "app.log"),
                "level": logging.INFO,
                "fmt": "[%(asctime)s] %(levelname)s in %(module)s:%(lineno)d - %(message)s",
                "max_bytes": max_bytes,
                "backup": backup_count + 5,
            },
            {
                "name": "error",
                "file": os.path.join(_LOGS_DIR, "errors.log"),
                "level": logging.ERROR,
                "fmt": "[%(asctime)s] %(levelname)s in %(module)s:%(lineno)d\n"
                "Message: %(message)s\nPath: %(pathname)s\n%(exc_info)s\n",
                "max_bytes": max_bytes,
                "backup": backup_count,
            },
            {
                "name": "security",
                "file": os.path.join(_LOGS_DIR, "security.log"),
                "level": logging.WARNING,
                "fmt": "[%(asctime)s] SECURITY - %(levelname)s\nUser: %(user)s | IP: %(ip)s\nMessage: %(message)s",
                "max_bytes": 5 * 1024 * 1024,
                "backup": 10,
            },
            {
                "name": "perf",
                "file": os.path.join(_LOGS_DIR, "performance.log"),
                "level": logging.INFO,
                "fmt": "[%(asctime)s] PERF - %(message)s",
                "max_bytes": 5 * 1024 * 1024,
                "backup": 5,
            },
        ]

        safe_filter = _SafeLogRecordFilter()

        for cfg in configs:
            handler = RotatingFileHandler(
                cfg["file"],
                maxBytes=cfg["max_bytes"],
                backupCount=cfg["backup"],
                encoding="utf-8",
            )
            handler.setLevel(cfg["level"])
            handler.setFormatter(logging.Formatter(cfg["fmt"], datefmt="%Y-%m-%d %H:%M:%S"))
            handler.addFilter(safe_filter)
            app.logger.addHandler(handler)
            cls._handlers[cfg["name"]] = handler

        app.logger.setLevel(logging.INFO if not app.debug else logging.DEBUG)

    @classmethod
    def _register_request_hooks(cls, app):
        """Register before_request / after_request hooks for performance timing.

        Note: g.request_id and g.request_start_time are also set by app.py's
        before_request hook (runs after this one, so it wins). The after_request
        only logs performance; X-Request-Id header is handled by app.py.
        """

        @app.before_request
        def _logging_before_request():
            if not hasattr(g, "request_start_time"):
                g.request_start_time = time.time()

        @app.after_request
        def _logging_after_request(response):
            from flask import request

            start = getattr(g, "request_start_time", None)
            if start:
                elapsed = time.time() - float(start or 0)
                if elapsed > 1.0:
                    current_app.logger.warning(
                        "SLOW REQUEST: %s %s -> %d (%.0fms)",
                        request.method,
                        request.path,
                        response.status_code,
                        elapsed * 1000,
                    )
                elif elapsed > 0.5:
                    current_app.logger.info(
                        "REQUEST: %s %s -> %d (%.0fms)",
                        request.method,
                        request.path,
                        response.status_code,
                        elapsed * 1000,
                    )
            return response

    @classmethod
    def register_slow_query_listener(cls, app):
        """Register SQLAlchemy engine event listener for slow queries.

        Replaces utils/performance_tracker.py → log_slow_queries()
        Idempotent: Engine listeners are process-global — registering them
        again (per app instance / reload) would duplicate every log line.
        """
        if cls._slow_query_listener_registered:
            app.logger.info("Slow query listener already registered — skipping duplicate")
            return
        cls._slow_query_listener_registered = True

        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        @event.listens_for(Engine, "before_cursor_execute")
        def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            conn.info.setdefault("query_start_time", []).append(time.time())

        @event.listens_for(Engine, "after_cursor_execute")
        def _after_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            total = time.time() - conn.info["query_start_time"].pop()
            if total > _SLOW_QUERY_THRESHOLD_S:
                # Route through app.logger so the configured handlers (including
                # performance.log) actually receive the record.
                cls.log_slow_query(statement, total)

        app.logger.info(
            "[OK] Slow query listener registered (threshold=%.1fms)",
            _SLOW_QUERY_THRESHOLD_S * 1000,
        )

    @classmethod
    def _register_teardown(cls, app):
        @app.teardown_appcontext
        def _logging_teardown(exc):
            pass

    #  WARNINGS CAPTURE

    @classmethod
    def _capture_warnings(cls, app):
        """Route Python warnings through the logging system.

        Captures DeprecationWarning, UserWarning, etc. from all libraries.
        """
        logging.captureWarnings(True)
        warnings_logger = logging.getLogger("py.warnings")
        warnings_logger.setLevel(logging.WARNING)

        original_showwarning = None
        try:
            import warnings as _builtin_warnings

            original_showwarning = _builtin_warnings.showwarning

            def _log_warning(message, category, filename, lineno, file=None, line=None):
                category_name = getattr(category, "__name__", None) or repr(category)
                msg = f"{category_name}: {message}"
                if has_request_context():
                    try:
                        from flask import request

                        msg += f" | route={request.method} {request.path}"
                    except Exception:
                        logger.debug(
                            "Failed to append request path to warning message",
                            exc_info=True,
                        )
                logger.warning(msg)
                original_showwarning(message, category, filename, lineno, file, line)

            _builtin_warnings.showwarning = _log_warning
            app.logger.info("[OK] Python warnings captured via logging")
        except Exception:
            app.logger.warning("[WARN] Could not hook warnings.showwarning")

    #  JSON LOGGING SETUP

    @classmethod
    def _setup_json_logging(cls, app):
        """Replace console formatters with JSON for log-aggregator pipelines."""
        for handler in logging.getLogger().handlers:
            if isinstance(handler, logging.StreamHandler):
                handler.setFormatter(_JsonFormatter())
        app.logger.info("[OK] JSON logging format active")

    #  SELF-DIAGNOSTICS

    @classmethod
    def _run_self_diagnostics(cls, app):
        """Verify log directory is writable and each handler file is accessible."""
        issues = []
        if not os.access(_LOGS_DIR, os.W_OK):
            issues.append(f"logs_dir={_LOGS_DIR} not writable")

        for name, handler in cls._handlers.items():
            if isinstance(handler, logging.handlers.RotatingFileHandler):
                try:
                    base_path = handler.baseFilename
                    if os.path.exists(base_path):
                        if not os.access(base_path, os.W_OK):
                            issues.append(f"{name}={base_path} not writable")
                    else:
                        parent = os.path.dirname(base_path)
                        if parent and not os.access(parent, os.W_OK):
                            issues.append(f"{name}={parent} not writable")
                except Exception as e:
                    issues.append(f"{name}=check_failed:{e}")

        if issues:
            for issue in issues:
                app.logger.warning("[DIAG] %s", issue)
        else:
            app.logger.info("[OK] All log handlers verified writable")

    #  ALERT CALLBACKS

    @classmethod
    def register_alert_callback(cls, fn):
        """Register a callable to be invoked on critical error escalation.

        The callable receives (category, level, message, occurrence_count).
        """
        cls._alert_callbacks.append(fn)

    @classmethod
    def _log(cls, level: int, msg: str, *args, **kwargs):
        logging.log(level, msg, *args, **kwargs)

    @classmethod
    def _fire_alert_callbacks(cls, category: str, level: str, message: str, count: int):
        if not cls._alert_callbacks:
            return
        for fn in cls._alert_callbacks:
            try:
                fn(category, level, message, count)
            except Exception:
                cls._log(logging.WARNING, "Alert callback %s failed", fn.__name__)  # type: ignore[attr-defined]

    #  TRACE ID PROPAGATION

    @classmethod
    def set_trace_id(cls):
        """Read X-Trace-Id from request headers, persist in g for correlation.

        Call from a before_request hook (high priority) so frontend errors
        can be linked to backend requests.
        """
        if not has_request_context():
            return
        from flask import request

        trace_id = request.headers.get("X-Trace-Id") or request.headers.get("X-Request-Id")
        if trace_id:
            g.request_id = trace_id
            g.trace_id = trace_id

    #  ERROR LOGGING (Database + File)

    @classmethod
    def log_error(
        cls,
        message: str,
        *,
        category: str = "BACKEND",
        level: str = "ERROR",
        source: str = "unknown",
        exception: BaseException | None = None,
        extra: dict[str, Any] | None = None,
        stack_trace: str | None = None,
        url: str | None = None,
        method: str | None = None,
        user_agent: str | None = None,
        ip_address: str | None = None,
        tenant_id: int | None = None,
        user_id: int | None = None,
        username: str | None = None,
        request_id: str | None = None,
    ) -> _DeliveryResult:
        """Persist error to database + file log.

        The explicit context kwargs (``tenant_id``/``user_id``/``request_id``
        and friends) win over whatever the request context would resolve —
        callers outside a request, or reporting on behalf of another tenant,
        pass them first-class. ``stack_trace`` fills the column when no live
        exception object exists (e.g. a forwarded frontend JS stack).
        """
        exc_type = type(exception).__name__ if exception else None
        trace = None
        if exception:
            trace = "".join(traceback.format_exception(type(exception), exception, exception.__traceback__))
        if not trace and stack_trace:
            trace = stack_trace[:_MAX_TRACE_LEN]

        row_id = cls._persist_error(
            message=message,
            category=category,
            level=level,
            source=source,
            exc_type=exc_type,
            stack_trace=trace,
            url=url,
            method=method,
            user_agent=user_agent,
            ip_address=ip_address,
            tenant_id=tenant_id,
            user_id=user_id,
            username=username,
            request_id=request_id,
            extra=extra,
        )
        try:
            logger.error(
                "[ErrorAuditLog %s] %s | source=%s | id=%s",
                category,
                message[:200],
                source,
                row_id,
            )
        except Exception:
            logger.warning("Failed to write error audit log entry to logger", exc_info=True)
        return row_id

    @classmethod
    def log_frontend_error(
        cls,
        message: str,
        *,
        level: str = "ERROR",
        source: str = "frontend.browser",
        url: str | None = None,
        user_agent: str | None = None,
        stack: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> _DeliveryResult:
        """Called by the JS-error endpoint (pre-validated payload)."""
        if stack and len(stack) > _MAX_TRACE_LEN:
            stack = stack[:_MAX_TRACE_LEN] + "\n...[truncated]"
        return cls._persist_error(
            message=message,
            category="FRONTEND",
            level=level,
            source=source,
            url=url,
            user_agent=user_agent,
            stack_trace=stack,
            extra=extra,
        )

    @classmethod
    def _persist_error(
        cls,
        message: str,
        *,
        category: str,
        level: str,
        source: str,
        exception: BaseException | None = None,
        exc_type: str | None = None,
        url: str | None = None,
        method: str | None = None,
        user_agent: str | None = None,
        ip_address: str | None = None,
        tenant_id: int | None = None,
        user_id: int | None = None,
        username: str | None = None,
        request_id: str | None = None,
        stack_trace: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> _DeliveryResult:
        from flask import request

        from extensions import db

        # Request context — explicit params WIN over context resolution so
        # callers outside a request (or reporting for another tenant) keep
        # their own first-class values in the row.
        ctx = _get_request_context()
        _url = url or ctx["url"]
        _method = method or ctx["method"]
        _ua = user_agent or ctx["ua"]
        _ip = ip_address or ctx["ip"]
        _user_id = user_id if user_id is not None else ctx["user_id"]
        _username = username if username is not None else ctx.get("username")
        _tenant_id = tenant_id if tenant_id is not None else ctx["tenant_id"]

        environment = "production"
        app_version = ""
        try:
            environment = current_app.config.get("APP_ENV") or current_app.config.get("FLASK_ENV", "production")
            app_version = current_app.config.get("APP_VERSION", "")
        except Exception:
            logger.debug("Failed to read app config for error context", exc_info=True)

        # Request ID
        request_id = request_id or _get_request_id()

        # Sanitize request data
        request_data = None
        if extra:
            request_data = _sanitize_dict(extra)
        elif has_request_context() and request:
            payload: dict[str, Any] = {}
            try:
                if request.is_json:
                    payload = request.get_json(silent=True) or {}
                else:
                    payload = request.form.to_dict() if request.form else {}
            except Exception:
                logger.debug("Failed to parse request payload for error context", exc_info=True)
            request_data = _sanitize_dict(payload)

        endpoint_path = ""
        try:
            if category == "FRONTEND" and _url:
                endpoint_path = urlparse(_url).path or _url[:200]
            elif has_request_context() and request:
                endpoint_path = request.path or ""
        except Exception:
            logger.debug("Failed to resolve endpoint path for error context", exc_info=True)

        # Fingerprint
        fp_message = message
        if category == "FRONTEND" and isinstance(request_data, dict):
            fp_message = str(request_data.get("fingerprint_key") or message)
        fingerprint = _make_fingerprint(category, exc_type or "", source, endpoint_path, fp_message)

        cls._rate_monitor.record(category)

        # Replay any error row a previous request had to queue before accepting
        # this one. This uses its own connection and never touches the caller's
        # session (an error handler must not be able to commit business work).
        cls._flush_error_outbox()

        # Dedup check
        occurrence = {
            "at": datetime.now(UTC).isoformat(),
            "message": (message or "")[:_MAX_MESSAGE_LEN],
            "stack_trace": ((stack_trace or "")[:_MAX_TRACE_LEN] if stack_trace else None),
            "request_id": request_id,
            "url": (_url or "")[:_MAX_URL_LEN],
            "method": (_method or "")[:10],
            "ip_address": (_ip or "")[:50],
            "user_id": _user_id,
            "username": _username,
            "tenant_id": _tenant_id,
            "level": (level or "ERROR")[:20],
        }
        dup_id = cls._find_duplicate(fingerprint)
        if dup_id:
            new_count = cls._bump_duplicate(dup_id, occurrence)
            if new_count and new_count >= _DEDUP_ESCALATION_THRESHOLD:
                cls._fire_alert_callbacks(category, level, message, new_count)
            return dup_id
        # The first occurrence is stored on the fresh row too, so a later
        # dedup hit can append to a complete history.
        if isinstance(request_data, dict):
            request_data = {**request_data, "occurrences": [occurrence]}
        else:
            request_data = {"occurrences": [occurrence]}

        # Fresh INSERT
        from sqlalchemy import text

        sql = text("""
            INSERT INTO error_audit_logs (
                fingerprint, occurrence_count, first_seen_at, last_seen_at,
                level, category, source, message, exception_type,
                stack_trace, request_id, url, method, ip_address, user_agent,
                environment, app_version, user_id, username, tenant_id, request_data,
                is_resolved, created_at
            ) VALUES (
                :fingerprint, 1, :now, :now,
                :level, :category, :source, :message, :exception_type,
                :stack_trace, :request_id, :url, :method, :ip_address, :user_agent,
                :environment, :app_version, :user_id, :username, :tenant_id, :request_data,
                false, :now
            ) RETURNING id
        """)

        params = {
            "fingerprint": fingerprint,
            "level": (level or "ERROR")[:20],
            "category": (category or "BACKEND")[:30],
            "source": (source or "unknown")[:100],
            "message": (message or "")[:_MAX_MESSAGE_LEN],
            "exception_type": (exc_type or "")[:200],
            "stack_trace": (stack_trace or "")[:_MAX_TRACE_LEN],
            "request_id": request_id,
            "url": (_url or "")[:_MAX_URL_LEN],
            "method": (_method or "")[:10],
            "ip_address": (_ip or "")[:50],
            "user_agent": (_ua or "")[:_MAX_UA_LEN],
            "environment": environment[:20],
            "app_version": (app_version or "")[:30],
            "user_id": _user_id,
            "username": (_username or "")[:100] if _username else None,
            "tenant_id": _tenant_id,
            "request_data": (json.dumps(request_data, ensure_ascii=False, default=str) if request_data else None),
            "now": datetime.now(UTC),
        }

        # One bounded attempt on the request path. The old five-try exponential
        # backoff slept up to ~8s inside error handlers: under a DB outage every
        # failing request held a worker while reporting the failure, which could
        # turn one DB fault into a 500 loop. Queue once, return a delivery status
        # (never a made-up row id), and let the next write replay the outbox.
        try:
            with db.engine.connect() as conn:
                result = conn.execute(sql, params)
                conn.commit()
                row = result.fetchone()

            # Check for rate spike after successful insert
            if cls._rate_monitor.spike(category):
                cls._fire_alert_callbacks(category, level, message, cls._rate_monitor.count(category))

            return row[0] if row else _DELIVERY_QUEUED
        except Exception:
            logger.error(
                "Error audit insert failed; queued for replay (category=%s source=%s)",
                category,
                source,
                exc_info=True,
            )
            queued = cls._append_outbox(
                _ERROR_OUTBOX_KIND,
                {
                    "fingerprint": fingerprint,
                    "level": (level or "ERROR")[:20],
                    "category": (category or "BACKEND")[:30],
                    "source": (source or "unknown")[:100],
                    "message": (message or "")[:_MAX_MESSAGE_LEN],
                    "exception_type": (exc_type or "")[:200],
                    "stack_trace": (stack_trace or "")[:_MAX_TRACE_LEN],
                    "request_id": request_id,
                    "url": (_url or "")[:_MAX_URL_LEN],
                    "method": (_method or "")[:10],
                    "ip_address": (_ip or "")[:50],
                    "user_agent": (_ua or "")[:_MAX_UA_LEN],
                    "environment": environment[:20],
                    "app_version": (app_version or "")[:30],
                    "user_id": _user_id,
                    "username": (_username or "")[:100] if _username else None,
                    "tenant_id": _tenant_id,
                    "request_data": (
                        json.dumps(request_data, ensure_ascii=False, default=str) if request_data else None
                    ),
                    "is_resolved": False,
                    "now": datetime.now(UTC).isoformat(),
                },
            )
            cls._fallback_write(
                f"[ERROR_AUDIT_FALLBACK] {category} | {message[:200]} | status={'queued' if queued else _DELIVERY_UNAVAILABLE}"
            )
            return _DELIVERY_QUEUED if queued else _DELIVERY_UNAVAILABLE

    @classmethod
    def _find_duplicate(cls, fingerprint: str) -> int | None:
        from sqlalchemy import text

        from extensions import db

        try:
            cutoff = datetime.now(UTC) - timedelta(minutes=_DEDUP_WINDOW_MINUTES)
            sql = text("""
                SELECT id FROM error_audit_logs
                WHERE fingerprint = :fp AND is_resolved = false AND last_seen_at > :cutoff
                ORDER BY last_seen_at DESC LIMIT 1
            """)
            with db.engine.connect() as conn:
                row = conn.execute(sql, {"fp": fingerprint, "cutoff": cutoff}).fetchone()
                return row[0] if row else None
        except Exception:
            logger.exception("LoggingCore occurrence query failed")
            return None

    @classmethod
    def _bump_duplicate(cls, log_id: int, occurrence: dict[str, Any]) -> int | None:
        """Increment a dedup row, append the occurrence and keep the last actor."""
        from sqlalchemy import text

        from extensions import db

        try:
            with db.engine.connect() as conn:
                current = conn.execute(
                    text("SELECT request_data FROM error_audit_logs WHERE id = :log_id"),
                    {"log_id": log_id},
                ).fetchone()
                if not current:
                    return None
                try:
                    data = json.loads(current[0]) if current[0] else {}
                except (TypeError, ValueError):
                    data = {}
                if not isinstance(data, dict):
                    data = {}
                occurrences = data.get("occurrences")
                occurrences = occurrences if isinstance(occurrences, list) else []
                occurrences.append(_sanitize_dict(occurrence))
                data["occurrences"] = occurrences[-20:]
                sql = text("""
                    UPDATE error_audit_logs
                    SET occurrence_count = occurrence_count + 1,
                        last_seen_at = :now,
                        message = :message,
                        stack_trace = COALESCE(:stack_trace, stack_trace),
                        request_data = :request_data,
                        user_id = COALESCE(:user_id, user_id),
                        username = COALESCE(:username, username),
                        request_id = COALESCE(:request_id, request_id),
                        ip_address = COALESCE(:ip_address, ip_address)
                    WHERE id = :log_id
                    RETURNING occurrence_count
                """)
                result = conn.execute(
                    sql,
                    {
                        "now": datetime.now(UTC),
                        "message": str(occurrence.get("message") or "")[:_MAX_MESSAGE_LEN],
                        "stack_trace": (
                            str(occurrence.get("stack_trace"))[:_MAX_TRACE_LEN]
                            if occurrence.get("stack_trace")
                            else None
                        ),
                        "request_data": json.dumps(data, ensure_ascii=False, default=str),
                        "user_id": occurrence.get("user_id"),
                        "username": occurrence.get("username"),
                        "request_id": occurrence.get("request_id"),
                        "ip_address": occurrence.get("ip_address"),
                        "log_id": log_id,
                    },
                )
                conn.commit()
                row = result.fetchone()
                return row[0] if row else None
        except Exception:
            logger.exception("LoggingCore dedup query failed")
            cls._fallback_write(
                f"[ERROR_AUDIT_COUNTED_FALLBACK] id={log_id} actor={occurrence.get('username') or '-'} "
                f"request={occurrence.get('request_id') or '-'}"
            )
            return None

    @classmethod
    def _fallback_write(cls, msg: str):
        try:
            sys.stderr.write(msg + "\n")
        except Exception:
            logger.debug("Failed to write fallback message to stderr", exc_info=True)

    #  ERROR QUERIES

    @classmethod
    def get_error_logs(
        cls,
        category: str = "",
        level: str = "",
        is_resolved: str = "",
        source: str = "",
        from_date: str = "",
        to_date: str = "",
        search: str = "",
        page: int = 1,
        per_page: int = 50,
    ):
        from extensions import db
        from models.error_audit_log import ErrorAuditLog

        query = ErrorAuditLog.query
        if category:
            query = query.filter_by(category=category)
        if level:
            query = query.filter_by(level=level)
        if is_resolved == "1":
            query = query.filter_by(is_resolved=True)
        elif is_resolved == "0":
            query = query.filter_by(is_resolved=False)
        if source:
            query = query.filter(ErrorAuditLog.source.ilike(f"%{source}%"))
        if from_date:
            try:
                fd = datetime.strptime(from_date, "%Y-%m-%d")
                query = query.filter(ErrorAuditLog.created_at >= fd)
            except Exception:
                logger.debug(
                    "Invalid from_date format '%s' in error logs query, ignoring filter",
                    from_date,
                    exc_info=True,
                )
        if to_date:
            try:
                td = datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)
                query = query.filter(ErrorAuditLog.created_at < td)
            except Exception:
                logger.debug(
                    "Invalid to_date format '%s' in error logs query, ignoring filter",
                    to_date,
                    exc_info=True,
                )
        if search:
            query = query.filter(
                db.or_(
                    ErrorAuditLog.message.ilike(f"%{search}%"),
                    ErrorAuditLog.exception_type.ilike(f"%{search}%"),
                    ErrorAuditLog.url.ilike(f"%{search}%"),
                )
            )
        query = query.order_by(ErrorAuditLog.last_seen_at.desc())
        pagination = query.paginate(page=page, per_page=per_page, error_out=False)

        categories = [
            r[0] for r in db.session.query(ErrorAuditLog.category).distinct().order_by(ErrorAuditLog.category).all()
        ]
        levels = [r[0] for r in db.session.query(ErrorAuditLog.level).distinct().order_by(ErrorAuditLog.level).all()]
        sources = [r[0] for r in db.session.query(ErrorAuditLog.source).distinct().order_by(ErrorAuditLog.source).all()]
        stats = {
            "total": ErrorAuditLog.query.count(),
            "unresolved": ErrorAuditLog.query.filter_by(is_resolved=False).count(),
            "critical": ErrorAuditLog.query.filter_by(level="CRITICAL").count(),
        }

        return pagination.items, pagination, categories, levels, sources, stats

    @classmethod
    def export_error_logs(
        cls,
        category: str = "",
        level: str = "",
        is_resolved: str = "",
        source: str = "",
        from_date: str = "",
        to_date: str = "",
        search: str = "",
        fmt: str = "json",
    ):
        from io import StringIO

        from models.error_audit_log import ErrorAuditLog

        query = ErrorAuditLog.query
        if category:
            query = query.filter_by(category=category)
        if level:
            query = query.filter_by(level=level)
        if is_resolved == "1":
            query = query.filter_by(is_resolved=True)
        elif is_resolved == "0":
            query = query.filter_by(is_resolved=False)
        if source:
            query = query.filter(ErrorAuditLog.source.ilike(f"%{source}%"))
        if from_date:
            try:
                fd = datetime.strptime(from_date, "%Y-%m-%d")
                query = query.filter(ErrorAuditLog.created_at >= fd)
            except Exception:
                logger.debug(
                    "Invalid from_date format '%s' in audit logs query, ignoring filter",
                    from_date,
                    exc_info=True,
                )
        if to_date:
            try:
                td = datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)
                query = query.filter(ErrorAuditLog.created_at < td)
            except Exception:
                logger.debug(
                    "Invalid to_date format '%s' in audit logs query, ignoring filter",
                    to_date,
                    exc_info=True,
                )
        if search:
            from extensions import db

            query = query.filter(
                db.or_(
                    ErrorAuditLog.message.ilike(f"%{search}%"),
                    ErrorAuditLog.exception_type.ilike(f"%{search}%"),
                    ErrorAuditLog.url.ilike(f"%{search}%"),
                )
            )
        logs = query.order_by(ErrorAuditLog.last_seen_at.desc()).all()
        cls._last_export_count = len(logs)

        def _truncate_stack_trace(
            stack_trace: str | None,
            max_len: int = 500,
            notice: str = "\n... [TRUNCATED - Full trace available in UI]",
        ) -> str:
            """One truncation policy for both export formats."""
            if not stack_trace:
                return ""
            if len(stack_trace) <= max_len:
                return stack_trace
            return stack_trace[:max_len] + notice

        if fmt == "json":
            data = [log.to_dict() for log in logs]
            # Truncate stack traces in JSON export
            for item in data:
                if item.get("stack_trace"):
                    item["stack_trace"] = _truncate_stack_trace(item["stack_trace"], notice="... [TRUNCATED]")
            return (
                json.dumps(data, ensure_ascii=False, indent=2, default=str),
                "application/json",
                "error_audit_logs.json",
            )

        if fmt != "txt":
            raise ValueError(f"Unsupported export format: {fmt}")

        buf = StringIO()
        buf.write("=" * 80 + "\nError Audit Logs Export\n")
        buf.write(f"Generated: {datetime.now(UTC).isoformat()}\n")
        buf.write(f"Count: {len(logs)}\n" + "=" * 80 + "\n\n")
        for log in logs:
            buf.write(f"ID: {log.id} | Level: {log.level} | Category: {log.category}\n")
            buf.write(f"Source: {log.source} | Time: {log.created_at.isoformat() if log.created_at else '-'}\n")
            buf.write(
                f"Actor: {log.username or '-'} (user={log.user_id or '-'}, tenant={log.tenant_id or '-'}) "
                f"| Request: {log.request_id or '-'}\n"
            )
            buf.write(f"Message: {log.message}\n")
            if log.stack_trace:
                buf.write(f"Stack: {_truncate_stack_trace(log.stack_trace)}\n")
            buf.write("-" * 80 + "\n\n")
        return (
            buf.getvalue().encode("utf-8"),
            "text/plain; charset=utf-8",
            "error_audit_logs.txt",
        )

    @classmethod
    def mark_error_resolved(cls, log_id: int, user_id: int, note: str = "") -> bool:
        from extensions import db
        from models.error_audit_log import ErrorAuditLog

        # Flush-only: the owner route owns the transaction boundary. Failures
        # propagate so its rollback discards the partial update instead of a
        # caught exception letting the boundary commit it.
        try:
            log = ErrorAuditLog.query.filter_by(id=log_id).first()
            if not log:
                # The route must not report success for an id that does not
                # exist (and no audit row should claim a resolution).
                return False
            log.is_resolved = True
            log.resolved_at = datetime.now(UTC)
            log.resolved_by = user_id
            log.resolution_note = note[:500]
            db.session.flush()
            return True
        except Exception:
            logger.exception("Error log resolve failed")
            raise

    @classmethod
    def clear_all_error_logs(cls, *, cutoff=None, actor_id: int | None = None) -> int:
        """Delete old error audit logs after leaving a durable purge record.

        ``cutoff`` is required by the owner route: an unbounded wipe of the
        whole error history is no longer possible from the UI.
        """
        from extensions import db
        from models.error_audit_log import ErrorAuditLog

        # Flush-only: the owner route owns the transaction boundary.
        try:
            query = ErrorAuditLog.query
            if cutoff is not None:
                query = query.filter(ErrorAuditLog.created_at < cutoff)
            sample_ids = [row[0] for row in query.with_entities(ErrorAuditLog.id).limit(50).all()]
            deleted = query.delete(synchronize_session=False)
            if deleted:
                cls.log_audit(
                    action="purge_error_logs",
                    table_name="error_audit_logs",
                    record_id=None,
                    changes={
                        "deleted": int(deleted),
                        "cutoff": (cutoff.isoformat() if hasattr(cutoff, "isoformat") else None),
                        "sample_ids": sample_ids,
                        "actor_id": actor_id,
                        "purged_at": datetime.now(UTC).isoformat(),
                    },
                    severity="high",
                )
            db.session.flush()
            return deleted
        except Exception:
            logger.exception("Clear all error logs failed")
            raise

    #  AUDIT LOGGING (Business Operations)

    @classmethod
    def log_audit(
        cls,
        action: str,
        table_name: str | None = None,
        record_id: int | None = None,
        changes: dict | None = None,
        severity: str = "low",
        *,
        out_of_band: bool = False,
    ) -> None:
        """Log a business operation to the audit_logs table.

        Inside a business transaction the row is staged on the caller's session
        (``add`` + ``flush`` only) so it commits or rolls back with the work it
        describes. A phantom audit row for a rolled-back sale is worse than a
        missing one. Callers provably outside a boundary (error/after_request
        handlers) pass ``out_of_band=True`` to keep the independent insert.

        Replaces:
          - utils/helpers.py → create_audit_log()
          - utils/advanced_audit.py → log_sensitive_action()
        """
        from sqlalchemy import text

        from extensions import db

        safe_changes = _sanitize_dict(changes) if isinstance(changes, dict) else changes
        # AuditLog has no severity/request_id columns yet (a migration would be
        # needed); carry both inside the existing JSON changes column so the
        # attribution is never dropped.
        if isinstance(safe_changes, dict):
            safe_changes = {
                **safe_changes,
                "_meta": {
                    "severity": severity,
                    "request_id": _get_request_id(),
                },
            }
        payload = {
            "tenant_id": None,
            "user_id": None,
            "action": action,
            "table_name": table_name,
            "record_id": record_id,
            "changes": json.dumps(safe_changes, ensure_ascii=False, default=str) if safe_changes else None,
            "ip_address": None,
            "user_agent": None,
            "created_at": datetime.now(UTC).isoformat(),
        }

        # A previous DB failure left a durable outbox row. Try it again before
        # accepting a new write so a transient outage does not lose history.
        cls._flush_audit_outbox(db=db, text=text)
        try:
            ctx = _get_request_context()
            payload.update(
                {
                    "tenant_id": ctx["tenant_id"],
                    "user_id": ctx["user_id"],
                    "ip_address": ctx["ip"],
                    "user_agent": ctx["ua"],
                }
            )
        except Exception as e:
            cls._fallback_write(f"[AUDIT_FALLBACK] action={action} table={table_name} error={e}")
            cls._append_audit_outbox(payload)
            return

        if not out_of_band and cls._session_has_pending_work(db):
            # Join the caller's transaction. Never commit here: the outer
            # atomic_transaction owns the boundary, and a rollback must remove
            # this row together with the business work it describes.
            from models.audit import AuditLog

            row = AuditLog(
                tenant_id=payload["tenant_id"],
                user_id=payload["user_id"],
                action=payload["action"],
                table_name=payload["table_name"],
                record_id=payload["record_id"],
                changes=payload["changes"],
                ip_address=payload["ip_address"],
                user_agent=payload["user_agent"],
                created_at=datetime.fromisoformat(str(payload["created_at"])),
            )
            db.session.add(row)
            try:
                db.session.flush()
            except Exception as e:
                # Do not poison the caller's transaction further. The object is
                # detached so a later flush cannot retry the same bad insert.
                with contextlib.suppress(Exception):
                    db.session.expunge(row)
                logger.error("Audit row could not join the caller's transaction", exc_info=True)
                cls._fallback_write(f"[AUDIT_FALLBACK] action={action} table={table_name} error={e}")
                cls._append_audit_outbox(payload)
            return

        # Out-of-band path: after_request / error handlers have no business
        # transaction to join, so an independent connection is safe (and keeps
        # the row even when the request's session is discarded at teardown).
        try:
            with db.engine.connect() as conn:
                conn.execute(
                    text(
                        "INSERT INTO audit_logs "
                        "(tenant_id, user_id, action, table_name, record_id, changes, "
                        " ip_address, user_agent, created_at) "
                        "VALUES (:tenant_id, :user_id, :action, :table_name, :record_id, "
                        " :changes, :ip_address, :user_agent, :created_at)"
                    ),
                    {**payload, "created_at": datetime.fromisoformat(str(payload["created_at"]))},
                )
                conn.commit()
        except Exception as e:
            cls._fallback_write(f"[AUDIT_FALLBACK] action={action} table={table_name} error={e}")
            cls._append_audit_outbox(payload)

    @staticmethod
    def _session_has_pending_work(db) -> bool:
        """True when an active boundary owns the session's uncommitted work.

        ``atomic_transaction`` publishes its nesting depth as a ContextVar, so
        an in-flight boundary is detected even before the first ORM write. The
        ORM check also covers callers that use a session-managed savepoint
        (tests, Celery tasks) without opening ``atomic_transaction``.
        """
        from utils.db_safety import _txn_depth

        if _txn_depth.get() > 0:
            return True
        try:
            session = db.session()
            return bool(session.in_transaction() and (session.new or session.dirty or session.deleted))
        except Exception:
            return False

    @staticmethod
    def _outbox_path(kind: str) -> str:
        return os.path.join(_LOGS_DIR, f"{kind}_outbox.jsonl")

    @staticmethod
    def _payload_key(payload: dict) -> str:
        """Stable identity of one queued row, used to dedupe replay."""
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _outbox_claim_path(path: str) -> str:
        return path + ".claimed"

    @classmethod
    def _append_outbox(cls, kind: str, payload: dict) -> bool:
        """Durably queue one row. Returns False if even the queue failed."""
        os.makedirs(_LOGS_DIR, exist_ok=True)
        path = cls._outbox_path(kind)
        key = cls._payload_key(payload)
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        if cls._payload_key(json.loads(line)) == key:
                            return True
                    except (TypeError, ValueError):
                        continue
        except FileNotFoundError:
            pass
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
            return True
        except OSError:
            logger.error("Failed to append %s outbox row", kind, exc_info=True)
            return False

    @classmethod
    def _restore_outbox(cls, path: str, pending: list[str]) -> None:
        """Atomically put unreplayed rows back, merging concurrent appends."""
        existing: list[str] = []
        try:
            with open(path, encoding="utf-8") as f:
                existing = [line for line in f if line.strip()]
        except FileNotFoundError:
            pass
        except OSError:
            logger.error("Failed to read %s while restoring outbox", path, exc_info=True)
            return
        seen: set[str] = set()
        merged: list[str] = []
        for line in existing + pending:
            try:
                key = cls._payload_key(json.loads(line))
            except (TypeError, ValueError):
                key = line
            if key in seen:
                continue
            seen.add(key)
            merged.append(line if line.endswith("\n") else line + "\n")
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(merged)
            os.replace(tmp, path)
        except OSError:
            logger.error("Failed to restore outbox %s", path, exc_info=True)
            with contextlib.suppress(OSError):
                os.remove(tmp)

    @classmethod
    def _claim_outbox(cls, path: str) -> str | None:
        """Atomically claim the outbox; returns the claimed file or None.

        ``os.replace`` is one filesystem operation, so only one worker wins a
        replay. A claim left behind by a crashed worker is folded back into the
        queue first; the database insert is idempotent, so a duplicate from a
        concurrent recovery is harmless.
        """
        claim = cls._outbox_claim_path(path)
        try:
            with open(claim, encoding="utf-8") as f:
                stale = [line for line in f if line.strip()]
            if stale:
                with open(path, "a", encoding="utf-8") as f:
                    f.writelines(line if line.endswith("\n") else line + "\n" for line in stale)
        except FileNotFoundError:
            pass
        except OSError:
            logger.error("Failed to recover stale outbox claim %s", claim, exc_info=True)
        try:
            os.replace(path, claim)
            return claim
        except FileNotFoundError:
            return None
        except OSError:
            logger.error("Failed to claim outbox %s", path, exc_info=True)
            return None

    @classmethod
    def _flush_outbox(
        cls,
        kind: str,
        *,
        insert_sql: str,
        normalize,
        db=None,
        text=None,
    ) -> None:
        """Replay one outbox in a single transaction, deduped by payload key.

        A savepoint per row isolates a bad row without committing the others;
        there is exactly one ``COMMIT`` for the whole batch and it happens on
        an independent connection, never on a request's session.
        """
        path = cls._outbox_path(kind)
        claim = cls._claim_outbox(path)
        if not claim:
            return
        try:
            with open(claim, encoding="utf-8") as f:
                lines = [line for line in f if line.strip()]
            if not lines:
                return
            unique: dict[str, tuple[str, dict]] = {}
            for line in lines:
                try:
                    row = json.loads(line)
                except (TypeError, ValueError):
                    continue
                unique[cls._payload_key(row)] = (line, row)
            if not unique:
                return

            if db is None:
                from extensions import db as _db

                db = _db
            if text is None:
                from sqlalchemy import text as _text

                text = _text
            insert = text(insert_sql)
            pending: list[str] = []
            try:
                with db.engine.connect() as conn:
                    for line, row in unique.values():
                        savepoint = conn.begin_nested()
                        try:
                            conn.execute(insert, normalize(row))
                            savepoint.commit()
                        except Exception:
                            savepoint.rollback()
                            pending.append(line)
                    conn.commit()
            except Exception:
                logger.error("Failed to replay %s outbox batch", kind, exc_info=True)
                pending = [line for line, _row in unique.values()]
            cls._restore_outbox(path, pending)
        finally:
            with contextlib.suppress(OSError):
                os.remove(claim)

    @staticmethod
    def _audit_outbox_path() -> str:
        return LoggingCore._outbox_path(_AUDIT_OUTBOX_KIND)

    @classmethod
    def _append_audit_outbox(cls, payload: dict) -> None:
        cls._append_outbox(_AUDIT_OUTBOX_KIND, payload)

    @classmethod
    def _flush_audit_outbox(cls, *, db=None, text=None) -> None:
        """Replay queued audit rows; keep only the ones that still fail.

        The ``WHERE NOT EXISTS`` guard makes replay idempotent even if a worker
        died after inserting but before dropping its claim: the same natural
        key can never produce a second row.
        """
        cls._flush_outbox(
            _AUDIT_OUTBOX_KIND,
            insert_sql=(
                "INSERT INTO audit_logs "
                "(tenant_id, user_id, action, table_name, record_id, changes, ip_address, user_agent, created_at) "
                "SELECT :tenant_id, :user_id, :action, :table_name, :record_id, :changes, "
                ":ip_address, :user_agent, :created_at "
                "WHERE NOT EXISTS (SELECT 1 FROM audit_logs WHERE action = :action "
                "AND table_name IS NOT DISTINCT FROM :table_name "
                "AND record_id IS NOT DISTINCT FROM :record_id "
                "AND tenant_id IS NOT DISTINCT FROM :tenant_id "
                "AND user_id IS NOT DISTINCT FROM :user_id "
                "AND created_at = :created_at)"
            ),
            normalize=lambda row: {
                **row,
                "created_at": (
                    datetime.fromisoformat(str(row["created_at"])) if row.get("created_at") else datetime.now(UTC)
                ),
            },
            db=db,
            text=text,
        )

    @classmethod
    def _flush_error_outbox(cls, *, db=None, text=None) -> None:
        """Replay queued error rows with the same idempotent single commit."""
        cls._flush_outbox(
            _ERROR_OUTBOX_KIND,
            insert_sql=(
                "INSERT INTO error_audit_logs ("
                "fingerprint, occurrence_count, first_seen_at, last_seen_at, "
                "level, category, source, message, exception_type, "
                "stack_trace, request_id, url, method, ip_address, user_agent, "
                "environment, app_version, user_id, username, tenant_id, request_data, "
                "is_resolved, created_at) "
                "SELECT :fingerprint, 1, :now, :now, "
                ":level, :category, :source, :message, :exception_type, "
                ":stack_trace, :request_id, :url, :method, :ip_address, :user_agent, "
                ":environment, :app_version, :user_id, :username, :tenant_id, :request_data, "
                ":is_resolved, :now "
                "WHERE NOT EXISTS (SELECT 1 FROM error_audit_logs WHERE fingerprint = :fingerprint "
                "AND request_id IS NOT DISTINCT FROM :request_id "
                "AND first_seen_at = :now)"
            ),
            normalize=lambda row: {**row, "now": datetime.fromisoformat(str(row["now"]))},
            db=db,
            text=text,
        )

    #  AUDIT QUERIES

    @classmethod
    def get_audit_logs(
        cls,
        tenant_id: int | None = None,
        page: int = 1,
        per_page: int = 50,
        action: str = "",
        user_id: int | None = None,
    ):
        from extensions import db
        from models.audit import AuditLog
        from models.user import User

        query = AuditLog.query
        if tenant_id:
            query = query.filter_by(tenant_id=tenant_id)
        if action:
            query = query.filter_by(action=action)
        if user_id:
            query = query.filter_by(user_id=user_id)

        pagination = query.order_by(AuditLog.created_at.desc()).paginate(page=page, per_page=per_page, error_out=False)

        base = AuditLog.query
        if tenant_id:
            base = base.filter_by(tenant_id=tenant_id)
        stats = {
            "total": base.count(),
            "today": base.filter(db.func.date(AuditLog.created_at) == db.func.current_date()).count(),
            "creates": base.filter_by(action="create").count(),
            "updates": base.filter_by(action="update").count(),
            "deletes": base.filter_by(action="delete").count(),
        }

        users = User.query.filter_by(is_active=True)
        if tenant_id:
            users = users.filter_by(tenant_id=tenant_id)
        users = users.all()

        return pagination.items, pagination, stats, users

    #  SECURITY LOGGING

    @classmethod
    def log_security(
        cls,
        event_type: str,
        message: str,
        *,
        user: str = "-",
        ip: str = "-",
        user_agent: str = "",
        severity: str = "medium",
    ) -> None:
        """Log security events to file + security_alerts table +
        ErrorAuditLog for CRITICAL / ERROR severity.

        Replaces:
          - utils/enhanced_logging.py → SecurityLogger
          - utils/advanced_audit.py → track_login_attempt (partial)
        """
        logging.warning(
            f"[SECURITY] {event_type}: {message}",
            extra={"user": user, "ip": ip},
        )

        # A security row must never own a commit boundary: a caller may be
        # midway through a business transaction, and a helper that commits here
        # would publish its half-finished work. Flush only; the caller commits.
        # Persistence failures are logged with the traceback and re-raised — a
        # silently dropped security alert is worse than a visible failure.
        try:
            from extensions import db
            from models.security_alert import SecurityAlert

            alert = SecurityAlert(
                alert_type=event_type,
                severity=severity,
                title=message[:200],
                description=message,
                ip_address=ip,
                username=str(user),
            )
            db.session.add(alert)
            db.session.flush()
        except Exception:
            logger.error("Failed to persist security alert for %s", event_type, exc_info=True)
            raise

        if severity in ("critical", "high"):
            cls.log_error(
                message=f"[SECURITY] {event_type}: {message}",
                category="SECURITY",
                level="CRITICAL" if severity == "critical" else "ERROR",
                source=f"security.{event_type}",
                extra={"event_type": event_type, "ip": ip, "username": str(user)},
            )

    #  EVENT HELPERS — unified audit reference
    #
    # These are thin wrappers around log_error() that tag the row with the
    # right category, so the owner's audit dashboard is the single reference
    # for every kind of failure the system can produce: security events,
    # financial/accounting events, database events and migration events.
    # Every one of them persists to error_audit_logs with a dedicated
    # category and a sanitised payload.

    @classmethod
    def log_security_event(
        cls,
        event_type: str,
        message: str,
        *,
        severity: str = "medium",
        source: str = "security",
        exception: BaseException | None = None,
        extra: dict[str, Any] | None = None,
        user: str = "-",
        ip: str = "-",
    ) -> _DeliveryResult:
        """Record a security event (failed login, permission denial, rate
        limit, CSRF failure, tenant-isolation violation, suspicious
        activity, ...) into the unified audit log."""
        level = "CRITICAL" if severity == "critical" else ("ERROR" if severity in ("high", "error") else "WARNING")
        return cls.log_error(
            message=f"[{event_type}] {message}",
            category="SECURITY",
            level=level,
            source=source,
            exception=exception,
            extra=extra,
            username=user if user and user != "-" else None,
            ip_address=ip if ip and ip != "-" else None,
        )

    @classmethod
    def log_financial_event(
        cls,
        event_type: str,
        message: str,
        *,
        severity: str = "high",
        source: str = "financial",
        exception: BaseException | None = None,
        extra: dict[str, Any] | None = None,
        tenant_id: int | None = None,
        user_id: int | None = None,
    ) -> _DeliveryResult:
        """Record a financial / accounting event (GL posting failure, balance
        mismatch, reconciliation failure, negative balance, stock-valuation
        anomaly, ...) into the unified audit log."""
        level = "CRITICAL" if severity == "critical" else ("ERROR" if severity in ("high", "error") else "WARNING")
        return cls.log_error(
            message=f"[{event_type}] {message}",
            category="FINANCIAL",
            level=level,
            source=source,
            exception=exception,
            extra=extra,
            tenant_id=tenant_id,
            user_id=user_id,
        )

    @classmethod
    def log_database_event(
        cls,
        event_type: str,
        message: str,
        *,
        severity: str = "high",
        source: str = "database",
        exception: BaseException | None = None,
        extra: dict[str, Any] | None = None,
        tenant_id: int | None = None,
    ) -> _DeliveryResult:
        """Record a database event (connection failure, constraint
        violation, migration failure, schema drift, ...) into the unified
        audit log."""
        level = "CRITICAL" if severity == "critical" else ("ERROR" if severity in ("high", "error") else "WARNING")
        return cls.log_error(
            message=f"[{event_type}] {message}",
            category="DATABASE",
            level=level,
            source=source,
            exception=exception,
            extra=extra,
            tenant_id=tenant_id,
        )

    @classmethod
    def log_migration_event(
        cls,
        event_type: str,
        message: str,
        *,
        severity: str = "high",
        source: str = "migration",
        exception: BaseException | None = None,
        extra: dict[str, Any] | None = None,
    ) -> _DeliveryResult:
        """Record a schema-migration event (a failed upgrade, a drift between
        the model and the database, a missing concept in the allow-list, ...)."""
        return cls.log_database_event(
            event_type=f"MIGRATION.{event_type}",
            message=message,
            severity=severity,
            source=source,
            exception=exception,
            extra=extra,
        )

    #  HEALTH CHECKS

    @classmethod
    def health_check(cls) -> dict:
        """Return system health status.

        Replaces:
          - utils/monitoring.py → HealthCheck
          - services/monitoring_service.py → get_system_health()
        """
        checks = {
            "database": cls._check_db(),
            "disk": cls._check_disk(),
            "memory": cls._check_memory(),
            "cpu": cls._check_cpu(),
        }
        return {
            "timestamp": datetime.now().isoformat(),
            "status": cls._derive_health_status(checks),
            **checks,
        }

    @staticmethod
    def _derive_health_status(checks: dict) -> str:
        """Overall status follows its sub-checks; it is never hardcoded."""
        values = list((checks or {}).values())
        if not values:
            return "unknown"
        if any(value.get("healthy") is False or value.get("status") in ("error", "unhealthy") for value in values):
            return "unhealthy"
        if any(value.get("status") == "warning" for value in values):
            return "warning"
        return "healthy"

    @classmethod
    def _check_db(cls) -> dict:
        from sqlalchemy import text

        from extensions import db

        try:
            db.session.execute(text("SELECT 1"))
            return {"status": "connected", "healthy": True}
        except Exception as e:
            return {"status": "error", "healthy": False, "error": str(e)}

    @classmethod
    def _check_disk(cls) -> dict:
        try:
            import shutil

            total, used, free = shutil.disk_usage(os.path.abspath(os.sep))
            percent = (used / total) * 100
            return {
                "total_gb": round(total / (1024**3), 2),
                "used_gb": round(used / (1024**3), 2),
                "free_gb": round(free / (1024**3), 2),
                "percent": round(percent, 1),
                "healthy": percent < 90,
            }
        except Exception:
            return {"healthy": True, "error": "unavailable"}

    @classmethod
    def _check_memory(cls) -> dict:
        try:
            import psutil

            mem = psutil.virtual_memory()
            return {
                "total_mb": round(mem.total / (1024**2), 2),
                "used_mb": round(mem.used / (1024**2), 2),
                "percent": mem.percent,
                "healthy": mem.percent < 85,
            }
        except ImportError:
            return {"healthy": True, "error": "psutil not available"}

    @classmethod
    def _check_cpu(cls) -> dict:
        try:
            import psutil

            cpu = psutil.cpu_percent(interval=0.5)
            return {"percent": cpu, "cores": psutil.cpu_count(), "healthy": cpu < 80}
        except ImportError:
            return {"healthy": True, "error": "psutil not available"}

    @classmethod
    def monitor_endpoint(cls, f):
        """Decorator to monitor individual endpoint performance.

        Replaces utils/monitoring.py → PerformanceMonitor.monitor_endpoint()
        and utils/performance_tracker.py → track_performance()
        """

        @wraps(f)
        def wrapper(*args, **kwargs):
            start = time.time()
            try:
                result = f(*args, **kwargs)
                duration = (time.time() - start) * 1000
                cls._log_perf(f.__name__, duration)
                return result
            except Exception:
                duration = (time.time() - start) * 1000
                cls._log_perf(f"{f.__name__} (ERROR)", duration)
                raise

        return wrapper

    @classmethod
    def _log_perf(cls, name: str, duration_ms: float):
        if duration_ms > _PERF_THRESHOLD_WARN_MS:
            logger.warning(f"SLOW ENDPOINT {name}: {duration_ms:.2f}ms")
        elif duration_ms > 20:
            logger.debug(f"ENDPOINT {name}: {duration_ms:.2f}ms")

    @classmethod
    def log_slow_query(cls, query_str: str, duration: float):
        """Log slow database queries through the app logger."""
        if duration > _SLOW_QUERY_THRESHOLD_S:
            message = f"SLOW QUERY ({duration * 1000:.1f}ms): {str(query_str)[:200]}"
            # No app context (e.g. an ORM listener in a background task) is
            # fine: the module logger below still records the query.
            with contextlib.suppress(RuntimeError):
                current_app.logger.warning("%s", message)
            # Keep the module logger in the path too: background tasks and
            # existing log processors watch it directly.
            logger.warning("%s", message)

    @classmethod
    def get_performance_metrics(cls) -> dict:
        """Read recent performance data from performance.log.

        Replaces services/monitoring_service.py → get_performance_metrics_data()
        """
        perf_file = os.path.join(_LOGS_DIR, "performance.log")
        slow = []
        if os.path.exists(perf_file):
            with open(perf_file, encoding="utf-8") as f:
                for line in f.readlines()[-200:]:
                    if "slow" in line.lower():
                        slow.append(line.strip())
        return {"slow_queries_count": len(slow), "slow_queries": slow[-20:]}

    #  APPLICATION METRICS

    @classmethod
    def get_app_metrics(cls) -> dict:
        """High-level application metrics for dashboards.

        Replaces services/monitoring_service.py → get_application_metrics()
        """
        from models import Customer, Product, Sale

        try:
            return {
                "total_sales": Sale.query.count(),
                "total_customers": Customer.query.count(),
                "total_products": Product.query.count(),
                "active_customers": Customer.query.filter_by(is_active=True).count(),
                "low_stock_products": Product.query.filter(Product.current_stock <= Product.min_stock_alert).count(),
            }
        except Exception as e:
            return {"error": str(e)}

    #  SYSTEM HEALTH (from monitoring_service)

    @classmethod
    def check_database(cls) -> dict:
        try:
            from sqlalchemy import text

            from extensions import db

            db.session.execute(text("SELECT 1"))
            return {"status": "connected", "healthy": True}
        except Exception as e:
            return {"status": "error", "healthy": False, "error": str(e)}

    @classmethod
    def get_disk_usage(cls) -> dict:
        try:
            import psutil

            disk = psutil.disk_usage("/")
            return {
                "total_gb": round(disk.total / (1024**3), 2),
                "used_gb": round(disk.used / (1024**3), 2),
                "free_gb": round(disk.free / (1024**3), 2),
                "percent": disk.percent,
                "healthy": disk.percent < 90,
            }
        except Exception:
            return {"healthy": True, "error": "unavailable"}

    @classmethod
    def get_memory_usage(cls) -> dict:
        try:
            import psutil

            memory = psutil.virtual_memory()
            return {
                "total_mb": round(memory.total / (1024**2), 2),
                "used_mb": round(memory.used / (1024**2), 2),
                "percent": memory.percent,
                "healthy": memory.percent < 85,
            }
        except Exception:
            return {"healthy": True, "error": "unavailable"}

    @classmethod
    def get_cpu_usage(cls) -> dict:
        try:
            import psutil

            cpu = psutil.cpu_percent(interval=1)
            return {
                "percent": cpu,
                "cores": psutil.cpu_count(),
                "healthy": cpu < 80,
            }
        except Exception:
            return {"healthy": True, "error": "unavailable"}

    @classmethod
    def get_system_health(cls) -> dict:
        checks = {
            "database": cls.check_database(),
            "disk": cls.get_disk_usage(),
            "memory": cls.get_memory_usage(),
            "cpu": cls.get_cpu_usage(),
        }
        return {
            "timestamp": datetime.now(UTC).isoformat(),
            **checks,
            "status": cls._derive_health_status(checks),
        }

    #  ACTIVITY MONITORING (Owner Dashboard)

    _TABLE_NAME_RE = re.compile(r"^[a-z0-9_]+$")
    _STATS_BLOCKED_TABLES = frozenset(
        {
            "users",
            "roles",
            "permissions",
            "tenants",
            "alembic_version",
            "payment_vault",
            "card_vault",
            "api_keys",
            "audit_logs",
        }
    )

    @classmethod
    def _is_sensitive_table(cls, table_name: str) -> bool:
        return (table_name or "").strip().lower() in cls._STATS_BLOCKED_TABLES

    @classmethod
    def _resolve_table_name(cls, table_name: str) -> str | None:
        from sqlalchemy import inspect

        from extensions import db

        if not table_name:
            return None
        normalized = table_name.strip().lower()
        if not cls._TABLE_NAME_RE.match(normalized):
            return None
        table_names = {name.lower(): name for name in inspect(db.engine).get_table_names()}
        return table_names.get(normalized)

    @classmethod
    def get_db_stats_context(cls) -> tuple[dict[str, int], int]:
        """Return row counts for all non-sensitive DB tables.

        Replaces services/monitoring_service.py → get_system_stats_context()
        """
        db_stats, restricted_count = cls._collect_db_stats()
        cls.log_audit(
            "view_system_stats",
            "database",
            0,
            {
                "visible_tables": len(db_stats),
                "restricted_tables": restricted_count,
            },
        )
        return db_stats, restricted_count

    @classmethod
    def _collect_db_stats(cls) -> tuple[dict[str, int], int]:
        from sqlalchemy import inspect

        from extensions import db
        from utils.safe_sql import count_query

        db_stats: dict[str, int] = {}
        restricted_count = 0
        visible_tables: list[str] = []

        try:
            # SQLAlchemy inspection works on PostgreSQL and SQLite alike; a
            # pg_catalog query silently returned an empty page on SQLite.
            # Enumerate the schema ONCE and resolve names from that map:
            # _resolve_table_name re-inspects the whole schema per call,
            # which made this page O(tables^2) reflections (5-10s).
            all_tables = inspect(db.engine).get_table_names()
            name_map = {name.lower(): name for name in all_tables}
            for table in all_tables:
                normalized = table.strip().lower()
                if not cls._TABLE_NAME_RE.match(normalized):
                    continue
                safe_table = name_map.get(normalized)
                if not safe_table:
                    continue
                if cls._is_sensitive_table(safe_table):
                    restricted_count += 1
                    continue
                if safe_table not in visible_tables:
                    visible_tables.append(safe_table)
        except Exception:
            logger.debug("Failed to list database tables for system stats", exc_info=True)

        if visible_tables:
            try:
                # One round-trip for every count: 181 sequential COUNT(*)
                # queries made this page take 5-10s. Identifiers come from
                # the DB catalog itself and are quote-escaped; counts stay
                # exact (no reltuples estimates).
                from sqlalchemy import text

                union_sql = " UNION ALL ".join(
                    "SELECT '{}' AS table_name, COUNT(*) AS row_count FROM \"{}\"".format(
                        t.replace("'", "''"), t.replace('"', '""')
                    )
                    for t in visible_tables
                )
                rows = db.session.execute(text(union_sql)).fetchall()
                db_stats = {str(name): int(count or 0) for name, count in rows}
            except Exception:
                logger.debug("UNION count failed; falling back to per-table counts", exc_info=True)
                for safe_table in visible_tables:
                    try:
                        count = db.session.execute(count_query(db.engine, safe_table)).scalar() or 0
                        db_stats[safe_table] = count
                    except Exception:
                        logger.debug("Count failed for table %s", safe_table, exc_info=True)

        return db_stats, restricted_count

    @classmethod
    def get_activity_context(cls, tenant_id: int | None, branch_id: int | None = None) -> dict:
        """Return recent activity for the owner dashboard.

        Replaces services/monitoring_service.py → get_activity_monitor_context()
        """
        from models import AuditLog, Sale, User

        audits = AuditLog.query
        if tenant_id is not None:
            audits = audits.filter(AuditLog.tenant_id == tenant_id)
        recent_audits = audits.order_by(AuditLog.created_at.desc()).limit(100).all()

        users = User.query.filter(
            User.last_seen >= datetime.now(UTC) - timedelta(minutes=30),
            User.is_active,
        )
        if tenant_id is not None:
            users = users.filter(User.tenant_id == tenant_id)
        active_users = users.all()

        # Sales window is platform-wide when no tenant is given (the owner
        # activity monitor): the count must come from its own COUNT query —
        # deriving it from the capped list understated it, and the old
        # tenant_id=None branch returned no sales at all, pinning the
        # owner's "Today Sales" tile at a permanent zero.
        sales_query = Sale.query.filter(Sale.created_at >= datetime.now(UTC) - timedelta(hours=24))
        if tenant_id is not None:
            sales_query = sales_query.filter(Sale.tenant_id == tenant_id)
        if branch_id is not None:
            sales_query = sales_query.filter(Sale.branch_id == branch_id)
        today_sales_count = sales_query.count()
        recent_sales = sales_query.order_by(Sale.created_at.desc()).limit(20).all()

        return {
            "recent_audits": recent_audits,
            "active_users": active_users,
            "recent_sales": recent_sales,
            "stats": {
                "active_now": len(active_users),
                "today_sales": today_sales_count,
                "recent_actions": len(recent_audits),
            },
        }

    @classmethod
    def get_performance_metrics_data(cls) -> dict:
        """Read performance.log and return slow-request data.

        The count covers the whole file (the previous last-200-lines window
        silently understated it once the log grew). ``slow_requests`` parses
        the ``PERF - SLOW REQUEST`` lines the timing middleware writes into
        structured entries; unparsed lines keep their raw text so older
        formats (``SLOW QUERY ...``) still render. ``slow_queries`` remains
        the raw list for backward compatibility.

        Replaces services/monitoring_service.py → get_performance_metrics_data()
        """
        import re

        basedir = os.path.abspath(os.path.join(os.path.dirname(str(__file__)), os.pardir))
        perf_file = os.path.join(basedir, "logs", "performance.log")
        slow_queries: list[str] = []

        if os.path.exists(perf_file):
            with open(perf_file, encoding="utf-8") as f:
                for line in f:
                    if "slow" in line.lower():
                        slow_queries.append(line.strip())

        pattern = re.compile(
            r"^\[(?P<timestamp>[^\]]+)\]\s*PERF - SLOW REQUEST:\s*(?P<method>\S+)\s+"
            r"(?P<path>\S+)\s+->\s*(?P<status>\d+)\s+\((?P<duration>\d+)ms\)"
        )
        slow_requests = []
        for raw in slow_queries[-20:]:
            match = pattern.search(raw)
            if match:
                slow_requests.append(
                    {
                        **match.groupdict(),
                        "duration_ms": int(match.group("duration")),
                        "raw": raw,
                    }
                )
            else:
                slow_requests.append(
                    {
                        "timestamp": "",
                        "method": "",
                        "path": "",
                        "status": "",
                        "duration": "",
                        "duration_ms": None,
                        "raw": raw,
                    }
                )

        return {
            "slow_queries_count": len(slow_queries),
            "slow_queries": slow_queries[-20:],
            "slow_requests": slow_requests,
        }

    @classmethod
    def log_performance_metric(cls, metric_name: str, value: float, tags: dict | None = None) -> None:
        """Write a metric to performance.log.

        Replaces services/monitoring_service.py → log_performance_metric()
        """
        try:
            basedir = os.path.abspath(os.path.join(os.path.dirname(str(__file__)), os.pardir))
            logs_dir = os.path.join(basedir, "logs")
            perf_file = os.path.join(logs_dir, "performance.log")
            os.makedirs(logs_dir, exist_ok=True)

            with open(perf_file, "a", encoding="utf-8") as f:
                ts = datetime.now().isoformat()
                tags_str = ",".join([f"{k}={v}" for k, v in (tags or {}).items()])
                f.write(f"{ts}|{metric_name}={value}|{tags_str}\n")
        except Exception:
            logger.debug("Failed to write performance metric to file", exc_info=True)

    #  SECURITY / DEVICE FINGERPRINT (from advanced_audit.py)

    @classmethod
    def generate_device_fingerprint(cls) -> str:
        """Generate a device fingerprint from request headers.

        Replaces utils/advanced_audit.py → generate_device_fingerprint()
        """
        from flask import request

        components = [
            request.headers.get("User-Agent", ""),
            request.headers.get("Accept-Language", ""),
            request.headers.get("Accept-Encoding", ""),
            str(request.headers.get("Sec-Ch-Ua-Platform", "")),
        ]
        raw = "|".join(components)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def track_login_attempt(cls, username: str, success: bool, ip_address: str) -> None:
        """Track login attempts and handle account lockout.

        Replaces utils/advanced_audit.py → track_login_attempt()
        """
        from extensions import db
        from models import User

        user = User.query.filter_by(username=username).first()
        if user:
            if success:
                user.login_attempts = 0
                user.last_login = datetime.now(UTC)
            else:
                user.login_attempts = (user.login_attempts or 0) + 1
                if user.login_attempts >= 5:
                    user.locked_until = datetime.now(UTC) + timedelta(minutes=15)
            # Callers (auth routes) own the transaction boundary. A helper that
            # commits here would publish their LoginHistory/AuditLog rows early;
            # on failure re-raise so a lockout counter is never silently lost.
            try:
                db.session.flush()
            except Exception:
                logger.error("Failed to persist login attempt for %s", username, exc_info=True)
                raise

    @classmethod
    def get_security_events(cls, user_id: int | None = None, days: int = 30, tenant_id=None) -> list:
        """Return recent security-related audit events.

        Replaces utils/advanced_audit.py → get_security_events()
        """
        from datetime import timedelta

        from models import AuditLog
        from utils.tenanting import get_active_tenant_id

        tid = tenant_id if tenant_id is not None else get_active_tenant_id()
        since = datetime.now(UTC) - timedelta(days=days)
        query = AuditLog.query.filter(AuditLog.created_at >= since)
        if tid is not None:
            query = query.filter(AuditLog.tenant_id == tid)
        if user_id:
            query = query.filter_by(user_id=user_id)
        query = query.filter(AuditLog.action.in_(["login", "logout", "delete", "update"])).order_by(
            AuditLog.created_at.desc()
        )

        return query.limit(100).all()

    #  AUTO-CLEANUP

    @classmethod
    def auto_cleanup(
        cls,
        error_retain_days: int = _ERROR_RETAIN_DAYS,
        audit_retain_days: int = _AUDIT_RETAIN_DAYS,
        login_retain_days: int = _LOGIN_RETAIN_DAYS,
    ) -> dict[str, Any]:
        """Delete old records from log tables to keep the database lean.

        Also checks disk usage and warns if space is low.

        Returns a dict of table → deleted_count.
        """
        from sqlalchemy import text

        from extensions import db

        results: dict[str, Any] = {}

        try:
            import shutil

            _total, _used, _free = shutil.disk_usage(os.path.abspath(os.sep))
            used_pct = (_used / _total) * 100
            results["disk_used_pct"] = round(used_pct, 1)
            if used_pct > _DISK_WARN_PERCENT:
                logger.warning(
                    "[CLEANUP] Disk at %.1f%% — above %.0f%% threshold. Free: %.1f GB",
                    used_pct,
                    _DISK_WARN_PERCENT,
                    _free / (1024**3),
                )
                results["disk_warning"] = True
        except Exception as e:
            logger.warning("[CLEANUP] Disk check failed: %s", e)

        # Log directory size
        try:
            log_dir_size = sum(
                os.path.getsize(os.path.join(dirpath, f))
                for dirpath, _dirnames, filenames in os.walk(_LOGS_DIR)
                for f in filenames
            )
            results["logs_dir_bytes"] = log_dir_size
            results["logs_dir_mb"] = round(log_dir_size / (1024**2), 2)
        except Exception:
            logger.debug("Failed to calculate logs directory size during cleanup", exc_info=True)

        cleanup_sql = {
            "error_audit_logs": ("DELETE FROM error_audit_logs WHERE is_resolved = true AND last_seen_at < :cutoff"),
            "audit_logs": "DELETE FROM audit_logs WHERE created_at < :cutoff",
        }

        retain_map = {
            "error_audit_logs": error_retain_days,
            "audit_logs": audit_retain_days,
        }

        for table, sql_text in cleanup_sql.items():
            try:
                cutoff = datetime.now(UTC) - timedelta(days=retain_map[table])
                with db.engine.connect() as conn:
                    result = conn.execute(text(sql_text), {"cutoff": cutoff})
                    conn.commit()
                    deleted = result.rowcount
                    results[table] = deleted
                    if deleted:
                        logger.info("[CLEANUP] Deleted %d rows from %s", deleted, table)
            except Exception as e:
                logger.warning("[CLEANUP] Failed to cleanup %s: %s", table, e)
                results[table] = 0

        return results

    @classmethod
    def schedule_cleanup(cls, app, interval_hours: int = 24, *, skip_if_scheduled: bool = False):
        """Schedule periodic auto-cleanup in a background thread.

        ``create_app()`` runs once in the web process but once *per task* in
        Celery. Deployment callers pass ``skip_if_scheduled=True`` so a second
        call for the same app never starts a second daemon thread.
        """
        import threading

        if skip_if_scheduled and app.extensions.get("logging_cleanup_scheduled"):
            app.logger.info("Log auto-cleanup already scheduled — skipping duplicate")
            return
        app.extensions["logging_cleanup_scheduled"] = True

        def _cleanup_worker():
            while True:
                try:
                    time.sleep(interval_hours * 3600)
                    with app.app_context():
                        deleted = cls.auto_cleanup()
                        app.logger.info("[CLEANUP] Completed: %s", deleted)
                except Exception as e:
                    app.logger.warning("[CLEANUP] Worker error: %s", e)
                    time.sleep(3600)

        thread = threading.Thread(target=_cleanup_worker, daemon=True)
        thread.start()
        app.logger.info("[OK] Log auto-cleanup scheduled every %d hours", interval_hours)
