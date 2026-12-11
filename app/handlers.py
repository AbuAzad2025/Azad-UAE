"""Error handlers for Azad Intelligent Systems ERP."""

import logging

from flask import flash, g, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from flask_wtf.csrf import CSRFError
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import HTTPException

from services.logging_core import LoggingCore
from utils.exceptions import PaymentRequired
from utils.logger import log_exception

logger = logging.getLogger(__name__)


def _wants_json_error_response():
    return (
        request.is_json
        or request.path.startswith("/api/")
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
    )


def register_error_handlers(app):
    """Register all error handlers on the Flask app."""

    @app.errorhandler(CSRFError)
    def handle_csrf_error(exc):
        LoggingCore.log_security_event(
            "CSRF_FAILURE",
            str(exc) or "CSRF validation failed",
            severity="medium",
            source="app.errorhandler.csrf",
            exception=exc,
        )
        if _wants_json_error_response():
            return (
                jsonify({"success": False, "error": "CSRF token missing or invalid"}),
                400,
            )
        if not current_user.is_authenticated:
            flash("Security token expired. Please sign in again.", "warning")
            return redirect(url_for("auth.login"))
        return render_template("errors/403.html"), 400

    @app.errorhandler(500)
    def handle_500(exc):
        LoggingCore.log_error(
            message=str(exc) or "Internal Server Error",
            source="app.errorhandler.500",
            exception=exc,
        )
        log_exception(
            str(exc) or "Internal Server Error",
            exception=exc,
            level="ERROR",
            tenant_id=getattr(g, "active_tenant_id", None),
            source="app.errorhandler.500",
            # LoggingCore.log_error above already persists the DB row — the
            # telemetry bridge would double-persist the same real event.
            _bridge=False,
        )
        if app.config.get("DEBUG"):
            raise exc
        return render_template("errors/500.html"), 500

    @app.errorhandler(404)
    def handle_404(exc):
        # Routine missing-page hits (probes, stale bookmarks, asset misses)
        # are server-log noise, not auditable errors: keep the file-log line,
        # stop persisting a DB row per hit.
        logger.warning("404 %s", request.path)
        if app.config.get("DEBUG"):
            raise exc
        return render_template("errors/404.html"), 404

    @app.errorhandler(403)
    def handle_403(exc):
        # Permission denials are overwhelmingly routine (expired sessions,
        # role-gated links, probes). Keep the server-log line; persistence
        # to the error audit DB is reserved for security-significant events
        # (CSRF failures, tenant-isolation violations, auth/rate limits).
        logger.warning("403 %s", request.path)
        if app.config.get("DEBUG"):
            raise exc
        description = getattr(exc, "description", "") or ""
        if _wants_json_error_response():
            return (
                jsonify(
                    {
                        "success": False,
                        "error": "PERMISSION_DENIED",
                        "message": description or "You do not have permission to perform this action",
                        "status": 403,
                    }
                ),
                403,
            )
        # اعرض سبب الرفض المخصص (مثل رسالة قفل الميزة) دون وصف Werkzeug الافتراضي
        default_desc = (
            "You don't have the permission to access the requested resource. "
            "It is either read-protected or not readable by the server."
        )
        g.denial_reason = description if description and description != default_desc else None
        return render_template("errors/403.html"), 403

    @app.errorhandler(PaymentRequired)
    def handle_402(exc):
        LoggingCore.log_error(
            message=f"Payment Required: {request.path}",
            category="BILLING",
            level="WARNING",
            source="app.errorhandler.402",
            exception=exc,
        )
        if app.config.get("DEBUG"):
            raise exc
        description = getattr(exc, "description", "") or ""
        g.denial_reason = description if description else None
        return render_template("errors/402.html"), 402

    @app.errorhandler(HTTPException)
    def handle_http_exception(exc):
        if exc.code in (401, 429):
            LoggingCore.log_security_event(
                "AUTH_OR_RATE_LIMIT",
                f"{exc.name}: {request.path}",
                severity="medium",
                source=f"app.errorhandler.http.{exc.code}",
                exception=exc,
            )
        elif exc.code is not None and exc.code >= 500:
            LoggingCore.log_error(
                message=f"{exc.name}: {request.path}",
                category="API",
                level="WARNING",
                source=f"app.errorhandler.http.{exc.code}",
                exception=exc,
            )
        else:
            # Other 4xx (400/405/409/422...) are client-driven noise: log to
            # file only, do not persist audit rows.
            logger.warning("%s %s %s", exc.code, exc.name, request.path)
        if _wants_json_error_response():
            body = jsonify(
                {
                    "success": False,
                    "error": exc.name,
                    "status": exc.code,
                }
            )
            # RFC 7231 section 6.5.5: a 405 response must advertise allowed methods
            valid_methods = getattr(exc, "valid_methods", None)
            if valid_methods:
                body.headers["Allow"] = ", ".join(valid_methods)
            return body, exc.code
        return exc

    @app.errorhandler(Exception)
    def handle_generic_exception(exc):
        if isinstance(exc, HTTPException):
            return exc
        # Tenant isolation violation → 403 Forbidden. Details stay in the
        # server-side log: echoing the exception back would disclose tenant
        # ids, table names and filters to the caller probing for a cross-tenant
        # read.
        if exc.__class__.__name__ == "TenantIsolationError":
            LoggingCore.log_error(
                message=str(exc),
                category="SECURITY",
                level="CRITICAL",
                source="app.errorhandler.tenant_isolation",
                exception=exc,
            )
            if _wants_json_error_response():
                return jsonify({"success": False, "error": "Forbidden"}), 403
            flash("طلب غير مسموح: تعذر الوصول إلى المورد المطلوب.", "danger")
            return render_template("errors/403.html"), 403
        category = "DATABASE" if isinstance(exc, SQLAlchemyError) else "BACKEND"
        source = "app.errorhandler.database" if category == "DATABASE" else "app.errorhandler.generic"
        LoggingCore.log_error(
            message=str(exc) or f"{type(exc).__name__} (no message)",
            category=category,
            source=source,
            exception=exc,
        )
        log_exception(
            str(exc) or f"{type(exc).__name__} (no message)",
            exception=exc,
            level="CRITICAL",
            tenant_id=getattr(g, "active_tenant_id", None),
            source=source,
            # LoggingCore.log_error above already persists the DB row — the
            # telemetry bridge would double-persist the same real event.
            _bridge=False,
        )
        if app.config.get("DEBUG"):
            raise exc
        return render_template("errors/500.html"), 500
