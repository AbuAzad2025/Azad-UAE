"""Flask application factory for Azad Intelligent Systems ERP."""

import atexit
import os
import secrets
import sys
import threading
import time
import uuid
from typing import Any, cast

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix

import config
from app.bootstrap import (
    _truthy,
    assert_runtime_role_least_privilege,
    run_boot_provisioning,
    verify_schema_revision,
)
from app.context import register_context_processors
from app.handlers import register_error_handlers
from app.integrity import _is_migration_command, run_system_integrity_check
from config import Config, assert_production_sanity, ensure_runtime_dirs
from extensions import db, init_extensions
from services.logging_core import LoggingCore
from utils import bootstrap_keys

try:
    from flask_compress import Compress  # noqa: F401

    COMPRESS_AVAILABLE = True
except ImportError:
    COMPRESS_AVAILABLE = False


def _is_upload_path(filename: str) -> bool:
    """True when a static-relative path belongs to the upload tree.

    The upload tree is "uploads/..." (tenant logos, product photos, store
    logos), so the test is "does the path contain an 'uploads' segment".
    """
    parts = str(filename or "").replace("\\", "/").split("/")
    return "uploads" in parts


def _install_persistent_upload_serving(app):
    """Serve uploaded files from the persistent root when one is configured.

    Uploaded files are written to config.UPLOAD_ROOT, which on a container
    platform is the attached disk. The URLs stay exactly the same
    (/static/uploads/...) because the upload tree mirrors the static layout -
    so no stored path and no template has to change, and the files survive a
    redeploy.

    Without a persistent root the upload root IS the static folder and this
    hook changes nothing.
    """
    upload_root = app.config.get("UPLOAD_ROOT")
    static_folder = app.static_folder
    if not upload_root or os.path.abspath(upload_root) == os.path.abspath(static_folder):
        return

    original_send_static_file = app.send_static_file

    def _send_static_file(filename):
        if _is_upload_path(filename):
            try:
                if os.path.isfile(os.path.join(upload_root, filename)):
                    return send_from_directory(upload_root, filename)
            except OSError:
                app.logger.warning("Upload not readable: %s", filename)
        return original_send_static_file(filename)

    # Assigned, not decorated: ``app.send_static_file`` is a bound method,
    # and using it as a decorator would CALL the original implementation with
    # the function as its filename argument.
    app.send_static_file = _send_static_file


def _running_in_celery_process() -> bool:
    """True when ``create_app`` runs inside a Celery worker/beat process.

    Celery tasks call ``create_app()`` per task. Hourly in-process schedulers
    belong to the web process only; a worker must not spawn one.
    """
    argv = " ".join(str(arg) for arg in sys.argv).lower()
    if "celery" in argv and ("worker" in argv or "beat" in argv):
        return True
    return bool(os.environ.get("CELERY_WORKER") or os.environ.get("CELERY_BEAT"))


def _start_web_process_schedulers(app) -> None:
    """Register deployment-neutral background workers once per app instance."""
    if _running_in_celery_process():
        app.logger.info("Auto-approval scheduler skipped in Celery process")
        return
    if _truthy(os.environ.get("DISABLE_AUTO_APPROVAL_SCHEDULER")):
        app.logger.info("Auto-approval scheduler disabled by configuration")
        return

    from services.auto_approval_service import schedule_auto_approval

    stop_event = threading.Event()
    try:
        handle = schedule_auto_approval(app, stop_event=stop_event, skip_if_scheduled=True)
    except Exception:
        # A scheduling failure must never take the web process down; the
        # owner panel still exposes the manual trigger.
        app.logger.warning("Auto-approval scheduler failed to start", exc_info=True)
        return
    app.extensions["auto_approval_scheduler"] = handle
    # Reuse the event that actually drives the worker: a guarded second call
    # returns the original handle rather than a fresh (unused) event.
    worker_stop = handle.get("stop_event", stop_event) if isinstance(handle, dict) else stop_event
    atexit.register(worker_stop.set)
    app.logger.info("Auto-approval scheduler registered")


def create_app(config_class=Config) -> Flask:
    config._init_env()
    # Flask app is inside app/ package; templates/static live at project root
    project_root: str = os.path.abspath(os.path.join(str(os.path.dirname(__file__)), ".."))
    app = Flask(
        __name__,
        template_folder=os.path.join(project_root, "templates"),
        static_folder=os.path.join(project_root, "static"),
    )
    app.config.from_object(config_class)

    # Bootstrap SECRET_KEY and CARD_ENCRYPTION_KEY outside Config class
    bootstrap_keys.bootstrap_keys(app, config.instance_dir)

    # Ensure runtime directories exist
    ensure_runtime_dirs(config_class)

    # Serve the uploaded files from the persistent root (see below).
    _install_persistent_upload_serving(app)

    # Verify production sanity (Database check)
    assert_production_sanity(config_class)

    # Dev mode: auto-generate owner password if empty
    if app.config.get("DEBUG") or app.config.get("APP_ENV", "production") != "production":
        if not os.environ.get("OWNER_PASSWORD"):
            import string

            _generated = "".join(secrets.choice(string.ascii_letters + string.digits + "@$!%*?&") for _ in range(20))
            app.config["OWNER_PASSWORD"] = _generated
            os.environ["OWNER_PASSWORD"] = _generated
            print(f"\r\n{'=' * 60}\r\n[DEV MODE] Auto-generated OWNER_PASSWORD: {_generated}\r\n{'=' * 60}\r\n")

    init_extensions(app)

    from extensions import login_manager
    from models.user import User

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id), execution_options={"skip_tenant_scope": True})

    @login_manager.unauthorized_handler
    def _handle_unauthorized():
        if request.path.startswith("/owner/"):
            abort(404)
        if request.path.startswith("/api/"):
            return jsonify(
                {
                    "error": "authentication_required",
                    "message": "Authentication is required to access this API endpoint",
                }
            ), 401
        flash("الرجاء تسجيل الدخول للوصول لهذه الصفحة", "warning")
        return redirect(url_for("auth.login"))

    LoggingCore.setup(app)
    LoggingCore.schedule_cleanup(app, skip_if_scheduled=True)

    # Zero-touch provisioning, phase 1: storage paths and schema health.
    # Idempotent and individually guarded. Runs after init_extensions so the
    # engine exists, and before the integrity/seed steps below so an incomplete
    # schema is reported before anything tries to write to it.
    run_boot_provisioning(app, phase="pre")

    # Production fail-closed: the web runtime must be the DML-only azad_app
    # role, never a superuser/createdb/createrole or the database/schema owner.
    # Migration commands are exempt (they use the separate azad_migrate role).
    # MANDATORY: this is a security check, not optional provisioning, so
    # SKIP_BOOT_PROVISIONING must never bypass it. A connection or privilege
    # check failure raises and prevents production startup.
    with app.app_context():
        assert_runtime_role_least_privilege()

        # Production fail-closed: never serve a database whose schema is not
        # this tree's migration head. Same rule as the runtime-role check
        # above: this is mandatory, so SKIP_BOOT_PROVISIONING /
        # SKIP_SYSTEM_INTEGRITY must not bypass it (migration commands are
        # exempt inside the guard itself).
        if not verify_schema_revision():
            raise RuntimeError(
                "Database schema revision does not match this code; refusing to start. "
                "Run 'flask db upgrade' with the migration role first."
            )

    # Opt-in N+1 profiler (QUERY_PROFILE=1). Off by default and inert when off.
    if os.environ.get("QUERY_PROFILE", "").strip().lower() in {"1", "true", "yes", "on"}:
        from utils.query_profiler import enable_profiling

        enable_profiling(app)

    # System integrity check
    #
    # Only when the schema is actually there. run_system_integrity_check seeds
    # permissions, roles, currencies and the GL chart, and its very first
    # statement is a SELECT against permissions - so on a database that has not
    # been migrated yet it raises UndefinedTable, the whole thing is caught and
    # logged, and then "System integrity check passed" is printed anyway. That
    # print is why this went unnoticed: it is a lie on an unmigrated database.
    schema_ready = app.extensions.get("schema_ready", True)
    if not schema_ready:
        app.logger.warning(
            "SystemInit: skipping seeding - the schema is not migrated. Run 'flask db upgrade', or set AUTO_MIGRATE=1."
        )
    elif not _truthy(os.environ.get("SKIP_SYSTEM_INTEGRITY")):
        print("Running system integrity check...")
        run_system_integrity_check(app)
        print("System integrity check passed")

    # Default tenant maintenance check at startup
    #
    # Skipped for migration commands and when the schema is not ready. It queries
    # the tenants table, so running it against an unmigrated database raised
    # UndefinedTable inside create_app and killed the boot - which is how a CI
    # step that legitimately does `create_app()` before `db.create_all()` could
    # never reach its own create_all. It is a data repair, not a precondition:
    # skipping it on a database with no tables loses nothing.
    if schema_ready and not _truthy(os.environ.get("SKIP_SYSTEM_INTEGRITY")) and not _is_migration_command():
        run_default_tenant_maintenance_api = None
        try:
            from services.maintenance_service import run_default_tenant_maintenance_api  # type: ignore[assignment]
        except ImportError:
            app.logger.debug("maintenance_service unavailable", exc_info=True)

        if run_default_tenant_maintenance_api is not None:
            try:
                with app.app_context():
                    result = run_default_tenant_maintenance_api()
                if result.get("action_needed"):
                    app.logger.info(f"[OK] Default tenant maintenance completed: {result}")
                else:
                    app.logger.info("[OK] Default tenant maintenance check passed - no action needed")
            except Exception:
                # Never fatal: a maintenance repair failing must not stop the
                # application from serving traffic.
                app.logger.warning("Default tenant maintenance failed; continuing", exc_info=True)
        else:
            app.logger.info("Default tenant maintenance service not available - skipping")

    # Zero-touch provisioning, phase 2: report the credential state *after*
    # seeding, so the operator sees the account that actually exists rather than
    # a pre-seed snapshot.
    run_boot_provisioning(app, phase="post")

    # Proxy Fix for Nginx/Cloudflare — opt-in only.
    # A client can send X-Forwarded-For/X-Forwarded-Host itself; trusting a hop
    # that is not a known proxy lets it forge the IP recorded in audit logs
    # and the host used for redirects. Operators behind a real proxy set the
    # exact hop counts explicitly (TRUSTED_PROXY_X_FOR / _X_HOST / _X_PREFIX).
    def _trusted_hops(key: str) -> int:
        try:
            return max(0, int(app.config.get(key, 0) or 0))
        except (TypeError, ValueError):
            return 0

    x_for = _trusted_hops("TRUSTED_PROXY_X_FOR")
    x_host = _trusted_hops("TRUSTED_PROXY_X_HOST")
    x_prefix = _trusted_hops("TRUSTED_PROXY_X_PREFIX")
    if any((x_for, x_host, x_prefix)):
        cast(Any, app).wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=x_for,
            x_host=x_host,
            x_prefix=x_prefix,
        )
        app.logger.info("ProxyFix enabled: x_for=%s x_host=%s x_prefix=%s", x_for, x_host, x_prefix)
    else:
        app.logger.info("ProxyFix disabled: proxy headers are not trusted")

    from bootstrap.blueprints import register_blueprints

    register_blueprints(app)

    @app.before_request
    def enforce_first_login_password_change():
        """Keep a freshly provisioned account on the password-change form.

        The marker is set by auth._perform_login from an audit-log flag so it
        survives a remember-cookie restore and needs no schema migration.
        """
        try:
            from utils.decorators import FORCE_PASSWORD_RESET_SESSION_KEY

            if not session.get(FORCE_PASSWORD_RESET_SESSION_KEY):
                return None
        except Exception:
            return None
        if request.path.startswith("/static/"):
            return None
        if request.endpoint in {
            "auth.force_change_password",
            "auth.logout",
            "auth.logout_confirm",
        }:
            return None
        return redirect(url_for("auth.force_change_password"))

    @app.before_request
    def storefront_custom_domain_redirect():
        """Route custom domain / subdomain to the tenant storefront catalog."""
        path = request.path or "/"
        if path.startswith(
            (
                "/.well-known/",
                "/favicon.ico",
                "/s/",
                "/static/",
                "/auth/",
                "/store/",
                "/api/",
                "/owner/",
                "/admin",
            )
        ):
            return None
        from services.store_service import StoreService

        store = StoreService.get_store_by_host(request.host)
        if store and StoreService.is_store_publicly_available(store):
            from flask import redirect, url_for

            return redirect(url_for("shop.catalog", slug=store.store_slug))
        return None

    @app.route("/favicon.ico")
    def favicon():
        return send_from_directory(
            str(app.static_folder),
            "favicon.ico",
            mimetype="image/vnd.microsoft.icon",
        )

    @app.route("/.well-known/appspecific/com.chrome.devtools.json")
    def chrome_devtools_metadata():
        return "", 204

    # Register error handlers
    register_error_handlers(app)

    # Explicit 503 error handler for service unavailable (tenant suspended, maintenance, etc.)
    @app.errorhandler(503)
    def handle_503(exc):
        from flask import render_template

        from services.logging_core import LoggingCore

        LoggingCore.log_error(
            message=f"Service Unavailable: {request.path}",
            category="SYSTEM",
            level="WARNING",
            source="app.errorhandler.503",
            exception=exc,
        )
        if app.config.get("DEBUG"):
            raise exc
        return render_template("errors/503.html"), 503

    # Register context processors
    register_context_processors(app)

    @app.before_request
    def before_request():
        g.request_start_time = time.time()
        from services.logging_core import LoggingCore

        LoggingCore.set_trace_id()
        if not hasattr(g, "request_id") or not g.request_id:
            g.request_id = str(uuid.uuid4())

        from utils.i18n import get_current_language, is_rtl

        g.lang_code = get_current_language()
        g.rtl = is_rtl()

        from flask_login import current_user as _cu

        from utils.auth_helpers import (
            PLATFORM_OWNER_BLOCKED_BLUEPRINTS,
            is_global_owner_user,
        )
        from utils.feature_guards import system_module_denial
        from utils.tenanting import _current_request_id, get_active_tenant_id, get_tenant_status

        g.active_tenant_id = None
        # Stamp which request the value below belongs to. `g` is scoped to the app
        # context, and an app context outlives a single request when anything
        # holds one open, so `g.active_tenant_id` can be read later by code that
        # is not inside the request that set it. utils/tenant_orm.py checks this
        # stamp before trusting the value.
        #
        # Must be the identity of the underlying request, not of the `request`
        # proxy: id() on a LocalProxy returns the id of the proxy instance, which
        # never matches what utils.tenanting._current_request_id() computes.
        g.active_tenant_request = _current_request_id()
        if _cu.is_authenticated:
            g.active_tenant_id = get_active_tenant_id(_cu)
            _bp = request.blueprint or ""
            # A tenantless platform owner works on tenants and the system only.
            # Tenant operations are off-limits even when the URL is pasted
            # directly; switching into a tenant restores the full surface.
            if is_global_owner_user(_cu) and g.active_tenant_id is None and _bp in PLATFORM_OWNER_BLOCKED_BLUEPRINTS:
                abort(403)
            _skip = {"", "auth", "public", "language", "tenants", "owner", "stock_sync"}
            if _bp not in _skip and request.endpoint != "static":
                if not is_global_owner_user(_cu):
                    system_module_denial(_bp)
                if not is_global_owner_user(_cu) and g.active_tenant_id is None:
                    abort(403)
                if g.active_tenant_id is not None and not is_global_owner_user(_cu):
                    status = get_tenant_status(g.active_tenant_id)
                    if not status["ok"]:
                        from flask import render_template

                        return (
                            render_template(
                                "public/tenant_suspended.html",
                                tenant=status.get("tenant"),
                                reason=status.get("reason") or "Tenant suspended",
                            ),
                            503,
                        )

                if g.active_tenant_id is not None and not is_global_owner_user(_cu) and _bp not in _skip:
                    from flask import render_template as _rt

                    from models.tenant import Tenant as _Tn

                    _tenant = db.session.get(_Tn, int(g.active_tenant_id))
                    if _tenant and not _tenant.is_lifetime and not _tenant.is_subscription_active():
                        return (
                            _rt(
                                "public/subscription_expired.html",
                                tenant=_tenant,
                            ),
                            402,
                        )

                if g.active_tenant_id is not None and not is_global_owner_user(_cu):
                    from models.tenant import Tenant as _Tn
                    from services.saas_provisioning_service import (
                        SaaSProvisioningService,
                    )

                    _t = db.session.get(_Tn, int(g.active_tenant_id)) if g.active_tenant_id else None
                    if _t and SaaSProvisioningService.is_demo_tenant(_t) and _bp in ("owner", "payment_vault"):
                        abort(404)

        return None

    # Security Headers + Request ID
    @app.after_request
    def add_security_headers(response):
        if "charset" not in response.content_type and response.content_type.startswith("text/"):
            response.headers["Content-Type"] = response.content_type + "; charset=utf-8"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        if hasattr(g, "request_id") and g.request_id:
            response.headers["X-Request-Id"] = g.request_id
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if request.path == "/static/pos-sw.js":
            response.headers["Service-Worker-Allowed"] = "/pos/"
            response.headers["Cache-Control"] = "no-cache"
        if not app.debug and app.config.get("APP_ENV", "").lower() == "production":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        csp_strict = app.config.get("CSP_STRICT", True)
        nonce = getattr(g, "csp_nonce", None)
        if nonce is None:
            nonce = secrets.token_urlsafe(16)
            g.csp_nonce = nonce
        nonce_directive = f"'nonce-{nonce}' "
        # Phase 1 complete: all inline blocks now carry a nonce, so unsafe-inline
        # is dropped when CSP_STRICT is True. Keep it only as an emergency rollback.
        unsafe_inline = "'unsafe-inline' " if not csp_strict else ""
        # Phase 2: no eval/new Function usage found in application code or bundled
        # vendor libs under static/, so unsafe-eval is dropped in strict mode.
        unsafe_eval = "'unsafe-eval' " if not csp_strict else ""
        # style= attributes are used pervasively across templates (hundreds of
        # sites) and cannot execute script — allow them in style-src. NOTE: a
        # nonce in style-src would make browsers IGNORE unsafe-inline, so style
        # gets unsafe-inline WITHOUT a nonce; script-src keeps the nonce.
        #
        # No font host: every family is served from this repository
        # (static/fonts/), so fonts.googleapis.com and fonts.gstatic.com are
        # NOT allowed any more. Leaving them allowed would have made the
        # "no third-party font" rule advisory - a stray Google Fonts link
        # would have been permitted by the browser and would have put a
        # render-blocking request from a host the runner does not control back
        # on the critical path to the first paint. See docs/LIGHTHOUSE_GATE.md.
        csp = (
            "default-src 'self'; "
            f"script-src 'self' {nonce_directive}{unsafe_inline}{unsafe_eval}https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
            f"style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
            # ReDoc ships its UI font as an embedded data URI and its mini logo
            # from cdn.redoc.ly. Allow only those two documented exceptions;
            # no third-party font host is reintroduced.
            "font-src 'self' https://cdnjs.cloudflare.com data:; "
            "img-src 'self' data: blob: https://cdn.redoc.ly; "
            "media-src 'self' data: blob:; "
            "connect-src 'self' wss: https://cdn.jsdelivr.net; "
            "frame-ancestors 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            # CSP_STRICT=false provides an instant rollback if anything breaks.
        )
        response.headers["Content-Security-Policy"] = csp
        return response

    register_all_listeners = None
    try:
        from models.events import register_all_listeners  # type: ignore[assignment]
    except ImportError:
        app.logger.debug("models.events unavailable", exc_info=True)

    if register_all_listeners is not None:
        try:
            with app.app_context():
                register_all_listeners()
        except ImportError:
            app.logger.warning("Event listeners not available")
    else:
        app.logger.warning("Event listeners not available")

    # Tenant ORM scoping (after all models are imported so registry is populated)
    # SECURITY-CRITICAL: this listener is the backbone of the multi-tenant
    # isolation model. If it fails to register, tenant auto-scoping is silently
    # DISABLED and any tenant could read/write another tenant's data. We must
    # NOT continue serving as if nothing happened.
    try:
        from utils.tenant_orm import register_tenant_orm_scoping

        register_tenant_orm_scoping(app)
        app.config["TENANT_ISOLATION_ACTIVE"] = True
    except Exception as exc:  # pragma: no cover - defensive backstop
        app.config["TENANT_ISOLATION_ACTIVE"] = False
        app.logger.critical(
            "[CRITICAL] Tenant ORM scoping FAILED to register: %s — "
            "multi-tenant isolation is DISABLED. Refusing to serve tenant "
            "traffic until this is resolved.",
            exc,
        )

        @app.before_request
        def _block_requests_without_isolation():
            from flask import abort

            # Allow owner/platform blueprints and static so the operator can
            # still reach health/diagnostics, but block tenant-data blueprints.
            from utils.tenant_orm import TENANT_DATA_BLUEPRINTS

            bp = (request.blueprint or "") if request else ""
            if bp in TENANT_DATA_BLUEPRINTS:
                abort(503, description="Tenant isolation unavailable")

    # Register CLI Commands
    register_cli_commands = None
    try:
        from cli_commands import register_cli_commands  # type: ignore[assignment]
    except ImportError:
        app.logger.debug("cli_commands unavailable", exc_info=True)

    if register_cli_commands is not None:
        try:
            register_cli_commands(app)
            app.logger.info("[OK] Enhanced CLI commands registered")
        except ImportError:
            app.logger.info("CLI commands not available - skipping")
        except Exception as e:
            app.logger.warning(f"CLI commands not registered: {e}")
    else:
        app.logger.info("CLI commands not available - skipping")

    # Structured JSON telemetry: bridge request values into contextvars so
    # events emitted anywhere (views, services, background threads) carry
    # tenant/user/request context. Registered LAST among before_request hooks
    # so g.request_id / g.active_tenant_id are already stamped above.
    from utils.logger import bind_context as _telemetry_bind
    from utils.logger import clear_context as _telemetry_clear
    from utils.logger import init_telemetry as _init_telemetry

    _init_telemetry(app)

    @app.before_request
    def _telemetry_bind_request_context():
        from flask_login import current_user as _cu

        _telemetry_bind(
            tenant_id=getattr(g, "active_tenant_id", None),
            user_id=_cu.id if getattr(_cu, "is_authenticated", False) else None,
            request_id=getattr(g, "request_id", None),
            # request.remote_addr is the WSGI-resolved peer (after ProxyFix
            # only when an operator explicitly trusted proxy hops). A raw
            # header here would let a caller attribute events to any IP.
            ip=request.remote_addr,
            endpoint=request.endpoint,
            method=request.method,
            request_start=time.monotonic(),
            duration_ms=None,
        )

    @app.after_request
    def _telemetry_stamp_duration(response):
        # Do NOT log every request — only finalize duration for events.
        _start = getattr(g, "request_start_time", None)
        if _start:
            _telemetry_bind(duration_ms=round((time.time() - float(_start)) * 1000, 2))
        return response

    @app.teardown_request
    def _telemetry_clear_request_context(exc):
        _telemetry_clear()

    # Hourly auto-approval: started here rather than under __main__ so WSGI
    # (wsgi.py:app) and gunicorn deployments get it too. The Celery guard and
    # the per-app guard in schedule_auto_approval prevent duplicate workers.
    _start_web_process_schedulers(app)

    app.logger.info("[OK] Application initialized successfully")

    return app
