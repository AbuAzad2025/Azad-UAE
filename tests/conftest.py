"""
Pytest configuration and shared fixtures for the Azad UAE ERP test suite.
"""

import contextlib
import json
import os
import shutil
import sys
from datetime import UTC
from pathlib import Path
from unittest.mock import MagicMock, NonCallableMock
from urllib.parse import unquote, urlparse, urlunparse

import dotenv
import pytest
from sqlalchemy import create_engine
from sqlalchemy import text as sa_text
from sqlalchemy.pool import NullPool

PROJECT_ROOT = os.path.dirname(os.path.dirname(__file__))
sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("APP_ENV", "testing")
os.environ.setdefault("FLASK_ENV", "testing")
os.environ.setdefault("DEBUG", "true")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-testing-only")
os.environ.setdefault("WTF_CSRF_ENABLED", "false")
os.environ.setdefault("CACHE_TYPE", "null")
os.environ.setdefault("CELERY_BROKER_URL", "memory://")
os.environ.setdefault("CELERY_RESULT_BACKEND", "memory://")
os.environ.setdefault("RATELIMIT_STORAGE_URI", "memory://")
os.environ.setdefault("SKIP_SYSTEM_INTEGRITY", "1")

# Mock external services for tests
os.environ.setdefault("HARDWARE_AGENT_URL", "http://127.0.0.1:8567")
os.environ.setdefault("REDIS_URL", "memory://")
os.environ.setdefault("SSE_BACKPLANE_URL", "memory://")

import fakeredis


def _init_project_imports():
    from app import create_app
    from extensions import db
    from services.logging_core import LoggingCore

    return create_app, db, LoggingCore


create_app, db, LoggingCore = _init_project_imports()

_DEV_DB_NAME = "azad_uae"
_TEST_DB_NAME = os.environ.get("PYTEST_DB_NAME", "azad_uae_test")
_PROTECTED_DATABASE_NAMES = frozenset(
    {
        "azad_uae",
        "azad_full2026",
        # The dedicated production database. Tests/fixtures/seeds/reset tools
        # must never touch it; production is protected by credentials +
        # permissions + connection guards, not by name alone.
        "azad_full2026_prod",
        "erp-full",
        "erp-lite",
        "erp_azad_full",
        "azad-finance",
        "postgres",
        "template0",
        "template1",
    }
)


def _assert_test_database_name_safe(name: str) -> None:
    if unquote(name).casefold() in _PROTECTED_DATABASE_NAMES:
        raise RuntimeError(f"Refusing to use protected database for tests: {name}")


def _parse_database_url(url: str):
    parsed = urlparse(url)
    db_name = (parsed.path or f"/{_DEV_DB_NAME}").lstrip("/").split("/")[0]
    return parsed, db_name


def _build_database_url(base_url: str, db_name: str) -> str:
    parsed, _ = _parse_database_url(base_url)
    return urlunparse(parsed._replace(path=f"/{db_name}"))


def _admin_database_url(url: str) -> str:
    return _build_database_url(url, "postgres")


def _resolve_test_database_url() -> str:
    """Never run pytest against a protected application or system database."""
    explicit = (os.environ.get("TEST_DATABASE_URL") or "").strip()
    if explicit:
        _, name = _parse_database_url(explicit)
        _assert_test_database_name_safe(name)
        return explicit

    base = (os.environ.get("DATABASE_URL") or "").strip()
    if not base:
        base = f"postgresql+psycopg2://postgres:123@localhost:5432/{_DEV_DB_NAME}"

    _, current_name = _parse_database_url(base)
    if current_name.endswith("_test"):
        _assert_test_database_name_safe(current_name)
        return base

    # Never inherit production credentials/host and run tests against a
    # production database. Production is protected by credentials + permissions
    # + connection guards, not by name alone.
    if current_name.casefold() in {"azad_full2026", "azad_full2026_prod"}:
        raise RuntimeError(f"Refusing to run tests against production database: {current_name}")
    _assert_test_database_name_safe(_TEST_DB_NAME)
    return _build_database_url(base, _TEST_DB_NAME)


def _admin_engine(url: str):
    """Create a throw-away admin engine with NullPool + short connect_timeout."""
    return create_engine(
        _admin_database_url(url),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
    )


# Databases this test process actually CREATED. Teardown may drop only these:
# a database that was supplied from outside (already existed, e.g. the shared
# azad_ops_audit) is never dropped, no matter what it is called. Name-based
# protection alone is not enough - an earlier run dropped azad_ops_audit that
# way because the teardown dropped whatever TEST_DATABASE_URL pointed at.
_DATABASES_CREATED_THIS_EXECUTION: set[str] = set()


def _ensure_postgres_database(url: str) -> bool:
    """Create the test database if missing; return True only when created here."""
    parsed, db_name = _parse_database_url(url)
    if not db_name:
        raise RuntimeError(f"Invalid database URL (no database name): {url}")
    _assert_test_database_name_safe(db_name)

    from sqlalchemy.exc import IntegrityError

    created = False
    admin_engine = _admin_engine(url)
    try:
        with admin_engine.connect() as conn:
            exists = conn.execute(
                sa_text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": db_name},
            ).scalar()
            if not exists:
                with contextlib.suppress(IntegrityError):
                    conn.execute(sa_text(f'CREATE DATABASE "{db_name}"'))
                    created = True
    finally:
        admin_engine.dispose()
    if created:
        _DATABASES_CREATED_THIS_EXECUTION.add(db_name)
    return created


def _terminate_database_connections(url: str) -> None:
    _, db_name = _parse_database_url(url)
    _assert_test_database_name_safe(db_name)
    admin_engine = _admin_engine(url)
    try:
        with admin_engine.connect() as conn:
            conn.execute(
                sa_text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :name AND pid <> pg_backend_pid()"
                ),
                {"name": db_name},
            )
    finally:
        admin_engine.dispose()


def _drop_postgres_database(url: str) -> None:
    parsed, db_name = _parse_database_url(url)
    _assert_test_database_name_safe(db_name)
    # Never drop the canonical disposable test database itself; it is protected
    # and reused across runs. (Production DBs are already blocked above.)
    if unquote(db_name).casefold() == "azad_ops_audit":
        raise RuntimeError("Refusing to drop canonical test database: azad_ops_audit")

    _terminate_database_connections(url)
    admin_engine = _admin_engine(url)
    try:
        with admin_engine.connect() as conn:
            conn.execute(sa_text(f'DROP DATABASE IF EXISTS "{db_name}"'))
    finally:
        admin_engine.dispose()


def _drop_test_database_if_owned(url: str) -> bool:
    """Teardown: drop only a database this execution created. Never an external one.

    Returns True when a drop was attempted.
    """
    _, db_name = _parse_database_url(url)
    if db_name not in _DATABASES_CREATED_THIS_EXECUTION:
        return False
    _drop_postgres_database(url)
    _DATABASES_CREATED_THIS_EXECUTION.discard(db_name)
    return True


_TEST_DATABASE_URL = _resolve_test_database_url()
os.environ["DATABASE_URL"] = _TEST_DATABASE_URL
os.environ["TEST_DATABASE_URL"] = _TEST_DATABASE_URL


# Hermetic test env: block python-dotenv from reloading the developer's real
# .env mid-session. config.py already imported load_dotenv at module level
# (initial app config still works), but services/ai_service.py and
# ai_knowledge/agents_core.py import it inside functions with override=True,
# which would re-pollute os.environ with real API keys and the dev
# DATABASE_URL during tests. CI has no .env; local must behave the same.
def _blocked_load_dotenv(*args, **kwargs):
    return False


dotenv.load_dotenv = _blocked_load_dotenv

# Global Python 3.14 Introspection Safeguard — instances raise AttributeError on __name__
if not getattr(NonCallableMock, "_azad_py314_name_guard", False):
    _orig_mock_getattr = NonCallableMock.__getattr__

    def _safe_mock_getattr(self, name):
        if name == "__name__":
            try:
                return _orig_mock_getattr(self, name)
            except AttributeError:
                return getattr(self, "_mock_name", None) or type(self).__name__
        return _orig_mock_getattr(self, name)

    NonCallableMock.__getattr__ = _safe_mock_getattr  # type: ignore[method-assign]
    NonCallableMock._azad_py314_name_guard = True

_LOGGING_CORE_METHODS = ("log_audit", "_fallback_write", "log_error", "log_security", "log_frontend_error")
_LOGGING_CORE_ORIGINALS = {name: LoggingCore.__dict__[name] for name in _LOGGING_CORE_METHODS}


def make_sync_logger_mock(name="logger"):
    """Synchronous logger MagicMock with __name__ for Python 3.14 introspection."""
    logger_mock = MagicMock(name=name)
    logger_mock.__name__ = name
    for method_name in ("debug", "info", "warning", "error", "exception", "critical"):
        method_mock = MagicMock(name=f"{name}.{method_name}")
        method_mock.__name__ = method_name
        setattr(logger_mock, method_name, method_mock)
    return logger_mock


def make_sync_current_app_mock(name="current_app"):
    """Patch-safe current_app stand-in with a named synchronous logger."""
    mock_app = MagicMock(name=name)
    mock_app.__name__ = name
    mock_app.logger = make_sync_logger_mock()
    return mock_app


class TestConfig:
    TESTING = True
    DEBUG = False
    SECRET_KEY = "test-secret-key"
    SQLALCHEMY_DATABASE_URI = _TEST_DATABASE_URL
    SQLALCHEMY_BINDS = {
        "reporting": {
            "url": _TEST_DATABASE_URL,
            "poolclass": NullPool,
            "pool_pre_ping": True,
            "connect_args": {"connect_timeout": 10},
        },
    }
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "poolclass": NullPool,
        "pool_pre_ping": True,
        # 3s proved flaky on hosts whose Postgres is still settling after
        # crash-recovery fsyncs; new-backend spawn occasionally exceeded it.
        # The session timezone is pinned to UTC, the way config.py pins it for
        # the application: the models store UTC-aware instants and the columns
        # are naive, so the session decides what actually lands in the column -
        # and a test that ran in the server's local zone would assert against
        # values the application never writes.
        "connect_args": {"connect_timeout": 10, "options": "-c timezone=UTC"},
    }
    WTF_CSRF_ENABLED = False
    CACHE_TYPE = "null"
    CELERY_BROKER_URL = "memory://"
    CELERY_RESULT_BACKEND = "memory://"
    RATELIMIT_STORAGE_URI = "memory://"
    RATELIMIT_DEFAULT = None
    MAIL_USERNAME = None
    MAIL_PASSWORD = None
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024
    ENABLE_MWAC = True
    # The production default: a posting that names a *concept* is resolved
    # through the tenant's GLAccountMapping row. The suite used to run with
    # this off, which proved a configuration production does not run - the
    # concept vocabulary, the on-demand provisioning and the refusal rail
    # were all dormant. It is on now, so the suite exercises the same
    # configuration as a live install.
    ENABLE_DYNAMIC_GL_MAPPING = True
    ENABLE_LANDED_COST_CAPITALIZATION = True
    ENABLE_ONLINE_EXCHANGE_RATE_FALLBACK = False
    ENABLE_ADVANCED_RECONCILIATION = True
    ENABLE_TREASURY = True
    ENABLE_LOCALIZATION_FRAMEWORK = False
    ENABLE_LOAD_TESTING = False
    ENABLE_FULL_REGRESSION = False
    DEFAULT_CURRENCY = "AED"
    JSON_AS_ASCII = False
    JSON_SORT_KEYS = False
    SESSION_COOKIE_NAME = "test_session"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = False
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SECURE = False
    REMEMBER_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = 3600
    MAX_LOGIN_ATTEMPTS = 5
    LOGIN_BLOCK_DURATION = 900
    CORS_ORIGINS = ["http://localhost:5000"]
    CORS_SUPPORTS_CREDENTIALS = True
    COMPRESS_MIMETYPES = [
        "text/html",
        "text/css",
        "text/xml",
        "text/plain",
        "application/json",
        "application/javascript",
    ]
    COMPRESS_LEVEL = 6
    COMPRESS_MIN_SIZE = 500
    COMPRESS_ALGORITHM = "gzip"
    APP_ENV = "testing"
    HOST = "127.0.0.1"
    PORT = 5000
    # Point flask-babel at the real compiled catalogs so template gettext
    # lookups behave exactly like production (TestConfig otherwise drops the
    # base Config's BABEL_TRANSLATION_DIRECTORIES, leaving Jinja's ``rv %
    # variables`` finalizer to choke on strings containing ``%``).
    BABEL_DEFAULT_LOCALE = "ar"
    BABEL_TRANSLATION_DIRECTORIES = os.path.join(PROJECT_ROOT, "translations")


_PYTEST_TEMP_INITIALIZED = False


def pytest_configure(config):
    """Ensure basetemp exists; clean only once per process (importlib may re-call)."""
    global _PYTEST_TEMP_INITIALIZED
    temp_dir = os.path.join(PROJECT_ROOT, "tests", ".pytest-temp")
    if not _PYTEST_TEMP_INITIALIZED:
        if os.path.isdir(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        os.makedirs(temp_dir, exist_ok=True)
        _PYTEST_TEMP_INITIALIZED = True
    elif not os.path.isdir(temp_dir):
        os.makedirs(temp_dir, exist_ok=True)


def _ensure_fk_anchor_user():
    """Create a committed anchor ``users.id=1`` row for the whole session.

    Dozens of legacy tests hardcode ``created_by=1`` / ``validated_by=1``
    FK references and historically passed only because an earlier test in
    the same process happened to leak a user with id 1. CI always runs
    whole directories in one process, so the leak is reliably present
    there; isolated local runs are not. Make the anchor deterministic
    instead of leak-dependent. The explicit id insert must be followed by
    a setval so the users sequence does not collide with the anchor.
    The anchor role intentionally uses the slug ``fk-anchor`` — never
    ``super_admin``: ``sample_role`` reuses an existing super_admin row
    as-is, so a permissionless anchor under that slug would strip every
    authenticated test of its permissions (403s).

    Idempotency hardening: the check-then-insert below races when two
    pytest processes share the same test database (parallel local runs),
    or when create_app() seeding leaves the scoped session dirty. Hence:
    rollback first, check via the ORM identity map, and swallow the
    IntegrityError if another path committed the anchor concurrently.
    """
    from sqlalchemy.exc import IntegrityError

    from models import Role, Tenant, User

    # Clear any leaked/aborted transaction state from create_app() so the
    # existence check sees committed truth, not a stale session snapshot.
    db.session.rollback()

    anchor = db.session.get(User, 1)
    if anchor:
        # Close the read transaction opened by session.get(). Leaving it
        # open keeps an AccessShare lock on users, which blocks
        # TRUNCATE-based cleanup helpers in other test modules forever.
        db.session.rollback()
        return
    try:
        tenant = Tenant(
            name="FK Anchor",
            name_ar="مرساة",
            slug="fk-anchor",
            email="fk-anchor@test.local",
            phone_1="0500000000",
            country="AE",
            subscription_plan="basic",
            default_currency="AED",
            base_currency="AED",
        )
        db.session.add(tenant)
        db.session.flush()
        role = db.session.query(Role).filter_by(slug="fk-anchor").first()
        if role is None:
            role = Role(name="FK Anchor", slug="fk-anchor", is_active=True)
            db.session.add(role)
            db.session.flush()
        user = User(
            id=1,
            username="fk-anchor",
            email="fk-anchor@test.local",
            full_name="FK Anchor",
            tenant_id=tenant.id,
            role_id=role.id,
            branch_id=None,
        )
        user.set_password("password123")
        db.session.add(user)
        db.session.flush()
        db.session.execute(sa_text("SELECT setval('users_id_seq', (SELECT MAX(id) FROM users))"))
        db.session.commit()
    except IntegrityError:
        # Another pytest process (shared test DB) or app seeding committed
        # the anchor concurrently — roll back and treat it as satisfied.
        db.session.rollback()


def _ensure_mock_fk_anchors():
    """Create committed anchor rows for hardcoded mock IDs (42, 2).

    Route unit tests use ``mock_user`` (id=42), payment payloads with
    ``supplier_id=2``, and HR workflows with ``manager_id=2``.
    When those tests trigger real DB inserts via services, PostgreSQL
    rejects the FK unless the referenced rows exist.  Seed them once per
    session alongside the existing ``users.id=1`` anchor.
    """
    from sqlalchemy.exc import IntegrityError

    from models import Role, Supplier, Tenant, User

    db.session.rollback()

    # Tenant id=1 is expected by mock_user (tenant_id=1) and hardcoded inserts
    tenant = db.session.get(Tenant, 1)
    if tenant is None:
        try:
            tenant = Tenant(
                id=1,
                name="Mock Anchor Tenant",
                name_ar="مستأجر وهمي",
                slug="mock-anchor-tenant",
                email="mock-anchor@test.local",
                phone_1="0500000000",
                country="AE",
                subscription_plan="basic",
                default_currency="AED",
                base_currency="AED",
            )
            db.session.add(tenant)
            db.session.flush()
            db.session.execute(sa_text("SELECT setval('tenants_id_seq', (SELECT MAX(id) FROM tenants))"))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            tenant = db.session.get(Tenant, 1)

    # The anchor tenant serves many hardcoded tenant_id=1 GL assertions; give
    # it the chart its postings resolve against, once per session.
    from services.gl_service import GLService
    from utils.tenanting import without_tenant_scope

    with without_tenant_scope():
        GLService.ensure_core_accounts(tenant_id=int(tenant.id))
    db.session.commit()

    # User id=42 (mock_user.id) — used as created_by / user_id in inserts
    user = db.session.get(User, 42)
    if user is None:
        role = db.session.query(Role).filter_by(slug="fk-anchor").first()
        if role is None:
            role = Role(name="FK Anchor", slug="fk-anchor", is_active=True)
            db.session.add(role)
            db.session.flush()
        try:
            user = User(
                id=42,
                username="mock-user-42",
                email="mock-user-42@test.local",
                full_name="Mock User 42",
                tenant_id=tenant.id,
                role_id=role.id,
                branch_id=None,
            )
            user.set_password("password123")
            db.session.add(user)
            db.session.flush()
            db.session.execute(sa_text("SELECT setval('users_id_seq', (SELECT MAX(id) FROM users))"))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()

    # User id=2 (hardcoded manager_id in HR service tests)
    user2 = db.session.get(User, 2)
    if user2 is None:
        role2 = db.session.query(Role).filter_by(slug="fk-anchor").first()
        if role2 is None:
            role2 = Role(name="FK Anchor", slug="fk-anchor", is_active=True)
            db.session.add(role2)
            db.session.flush()
        try:
            user2 = User(
                id=2,
                username="mock-user-2",
                email="mock-user-2@test.local",
                full_name="Mock User 2",
                tenant_id=tenant.id,
                role_id=role2.id,
                branch_id=None,
            )
            user2.set_password("password123")
            db.session.add(user2)
            db.session.flush()
            db.session.execute(sa_text("SELECT setval('users_id_seq', (SELECT MAX(id) FROM users))"))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()

    # Supplier id=2 (hardcoded supplier_id in payment route tests)
    supplier = db.session.get(Supplier, 2)
    if supplier is None:
        try:
            supplier = Supplier(
                id=2,
                tenant_id=tenant.id,
                name="Mock Supplier 2",
                email="mock-supplier-2@test.local",
                phone="0500000000",
            )
            db.session.add(supplier)
            db.session.flush()
            db.session.execute(sa_text("SELECT setval('suppliers_id_seq', (SELECT MAX(id) FROM suppliers))"))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()


@pytest.fixture(scope="session")
def app():
    """Create Flask app against an isolated PostgreSQL test database."""
    _terminate_database_connections(_TEST_DATABASE_URL)
    _ensure_postgres_database(_TEST_DATABASE_URL)
    os.environ["SKIP_SYSTEM_INTEGRITY"] = "1"

    original_log_error = LoggingCore.log_error
    original_log_frontend = LoggingCore.log_frontend_error
    LoggingCore.log_error = lambda *args, **kwargs: None
    LoggingCore.log_frontend_error = lambda *args, **kwargs: None

    _app = create_app(config_class=TestConfig)

    with _app.app_context():
        # Build the test schema with Alembic, the same source production uses.
        #
        # This used to be db.create_all(), on the reasoning that the test
        # database is always fresh so no migration is needed. That reasoning is
        # wrong in a way that mattered: create_all() builds tables from model
        # metadata alone, so every CHECK constraint, and every data backfill,
        # that exists only in a migration simply did not exist in the test
        # database. The suite therefore could not have caught a constraint
        # being too narrow - which is exactly what CI run 36606499121 hit, where
        # ck_purchases_status rejected valid purchase statuses in a migrated
        # environment. The tests passed locally and failed in CI, permanently
        # and confusingly, because the two were testing different schemas.
        #
        # alembic.command.upgrade() is given this engine explicitly so it does
        # not build a second one. That was the connection-exhaustion concern
        # behind the original choice, and it is still worth honouring: CI's
        # PostgreSQL has a low max_connections and every parallel job shares
        # it.
        from alembic import command as alembic_command
        from alembic.config import Config as AlembicConfig

        _migrations_dir = Path(__file__).resolve().parents[1] / "migrations"
        _alembic_cfg = AlembicConfig(str(_migrations_dir / "alembic.ini"))
        # migrations/alembic.ini carries no script_location of its own - the
        # Flask-Migrate CLI supplies it - so it has to be set here or Alembic
        # cannot find env.py.
        _alembic_cfg.set_main_option("script_location", str(_migrations_dir))
        _alembic_cfg.set_main_option("sqlalchemy.url", _TEST_DATABASE_URL)
        alembic_command.upgrade(_alembic_cfg, "head")

        _ensure_fk_anchor_user()
        _ensure_mock_fk_anchors()
        yield _app
        with contextlib.suppress(Exception):
            db.session.remove()
        with contextlib.suppress(Exception):
            db.engine.dispose()
        with contextlib.suppress(Exception):
            db.engines["reporting"].dispose()
        try:
            from sqlalchemy.orm import close_all_sessions

            close_all_sessions()
        except Exception:
            pass

    LoggingCore.log_error = original_log_error
    LoggingCore.log_frontend_error = original_log_frontend

    keep_db = os.environ.get("PYTEST_KEEP_TEST_DB", "").lower() in ("1", "true", "yes")
    if not keep_db:
        # Only a database created by THIS execution is disposable. An
        # externally supplied database (shared azad_ops_audit, CI service, ...)
        # is never dropped by test teardown.
        with contextlib.suppress(Exception):
            _drop_test_database_if_owned(_TEST_DATABASE_URL)


# ── Template rendering coverage tracker ──────────────────────────────────
# Records which Jinja2 templates were rendered during tests so the CI
# coverage-report job can compute "frontend template coverage".
# Uses a blinker signal connected to ALL Flask apps via the "namespace" signal
# pattern — no dependency on any specific fixture scope.
_TEMPLATE_COVERAGE_TRACKER: set[str] = set()
_SIGNAL_CONNECTED = False


def _on_template_rendered(sender, template, context=None, **_extra):
    name = getattr(template, "name", None)
    if name:
        _TEMPLATE_COVERAGE_TRACKER.add(name)


def _ensure_signal_connected():
    """Connect to the global template_rendered signal once (catches all apps)."""
    global _SIGNAL_CONNECTED
    if _SIGNAL_CONNECTED:
        return
    try:
        from flask import template_rendered

        template_rendered.connect(_on_template_rendered)
        _SIGNAL_CONNECTED = True
    except Exception:
        pass


def pytest_runtest_setup(item):
    _ensure_signal_connected()


# Test input that must not be reported as a project warning.
#
# tests/unit/services/test_logging_core_second_pass.py calls
# ``warnings.showwarning("dep msg", DeprecationWarning, ...)`` directly, to drive
# ``LoggingCore._capture_warnings`` with a warning and with a failing append. The
# message is synthetic, but it still lands in pytest's warning summary and
# surfaces as a CI annotation on every services run.
#
# It cannot be suppressed with a ``filterwarnings`` entry, because filters apply
# to ``warnings.warn()``; a direct ``showwarning()`` call goes straight to the
# recorder. This hook is the one place that can drop it, and it matches on the
# exact message so every genuine DeprecationWarning is still reported.
_SYNTHETIC_WARNING_MESSAGES = frozenset({"dep msg"})


def pytest_warning_recorded(warning_message, when, nodeid, location):  # noqa: ARG001
    if when != "runtest":
        return None
    message = getattr(warning_message, "message", None)
    if isinstance(message, str) and message.strip() in _SYNTHETIC_WARNING_MESSAGES:
        return False
    return None


def pytest_sessionfinish(session, exitstatus):
    try:
        out_path = os.path.join(PROJECT_ROOT, "templates_rendered.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(sorted(_TEMPLATE_COVERAGE_TRACKER), f, indent=2)
    except Exception:
        pass


_POLLUTED_MODEL_SPECS = (
    ("sale", "Sale"),
    ("product", "Product"),
    ("customer", "Customer"),
    ("payment", "Payment"),
    ("user", "User"),
    ("purchase", "Purchase"),
    ("expense", "Expense"),
    ("supplier", "Supplier"),
    ("cheque", "Cheque"),
    ("donation", "Donation"),
    ("package", "Package"),
    ("audit", "AuditLog"),
    ("gl", "GLJournalEntry"),
    ("gl", "GLJournalLine"),
    ("gl", "GLAccount"),
    ("budget", "Budget"),
    ("card_payment", "CardPayment"),
    ("card_vault", "CardVault"),
    ("branch", "Branch"),
    ("warehouse", "Warehouse"),
    ("tenant", "Tenant"),
    ("tenant_store", "TenantStore"),
    ("partner", "Partner"),
    ("projects", "Project"),
    ("helpdesk", "Ticket"),
    ("payroll", "Employee"),
    ("payroll", "PayrollTransaction"),
    ("invoice_settings", "InvoiceSettings"),
    ("tenant", "Tenant"),
    ("pos_order_type", "PosOrderType"),
    ("pos_floor", "PosFloor"),
    ("pos_floor", "PosTable"),
    ("pos_floor", "PosTableOrder"),
    ("pos_kds_order", "PosKdsOrder"),
    ("pos_printer", "PosPrinter"),
    ("pos_shift", "PosShift"),
    ("pos_session", "PosSession"),
    ("product_price_tier", "ProductPriceTier"),
)


@pytest.fixture(autouse=True)
def _cleanup_db_connections(app):
    """Dispose db connections after each test to prevent connection exhaustion."""
    yield
    # If the previous test left an invalidated transaction, roll it back before
    # closing the session so the next test starts with a clean connection.
    with contextlib.suppress(Exception):
        db.session.rollback()
    with contextlib.suppress(Exception):
        db.session.remove()
    with contextlib.suppress(Exception):
        db.engine.dispose()
    with contextlib.suppress(Exception):
        db.engines["reporting"].dispose()


def _restore_polluted_model_queries():
    """Undo leaked MagicMock assignments on ORM model classes/query descriptors."""
    import importlib
    from unittest.mock import MagicMock, NonCallableMock

    import models

    polluted_types = (MagicMock, NonCallableMock)
    for mod_name, cls_name in _POLLUTED_MODEL_SPECS:
        mod = importlib.import_module(f"models.{mod_name}")
        real_cls = getattr(mod, cls_name)
        pkg_cls = getattr(models, cls_name, None)
        if isinstance(pkg_cls, polluted_types):
            setattr(models, cls_name, real_cls)
        query = getattr(real_cls, "query", None)
        if isinstance(query, polluted_types) and "query" in real_cls.__dict__:
            delattr(real_cls, "query")


def _resync_service_model_bindings():
    """Rebind models.* on loaded service modules after mock patches."""
    import sys
    from unittest.mock import MagicMock, NonCallableMock

    import models

    polluted_types = (MagicMock, NonCallableMock)
    model_exports = [name for name in models.__all__ if isinstance(getattr(models, name, None), type)]

    for mod_name, mod in list(sys.modules.items()):
        if not mod_name.startswith("services."):
            continue
        if mod is None:
            continue
        for name in model_exports:
            if not hasattr(mod, name):
                continue
            bound = getattr(mod, name)
            real = getattr(models, name)
            if bound is not real or isinstance(bound, polluted_types):
                setattr(mod, name, real)


_SESSION_METHODS_TO_CHECK = (
    "query",
    "get",
    "add",
    "commit",
    "rollback",
    "flush",
    "delete",
    "execute",
    "scalar",
    "remove",
    "expire_all",
)


def _session_is_polluted(session_obj):
    """True when the scoped session or any common method was replaced by a mock."""
    from unittest.mock import MagicMock, NonCallableMock

    polluted_types = (MagicMock, NonCallableMock)
    if isinstance(session_obj, polluted_types):
        return True
    for method_name in _SESSION_METHODS_TO_CHECK:
        try:
            if isinstance(getattr(session_obj, method_name), polluted_types):
                return True
        except Exception:
            return True
    return False


def _resync_service_db_bindings():
    """Rebind services.*.db, routes.*.db (and extensions.db) to the pristine instance.

    Never ``importlib.reload(extensions)``: reloading fabricates a second
    SQLAlchemy instance that is registered with no Flask app, and rebinding
    every service to it permanently breaks any later request that touches
    the DB ("current Flask app is not registered with this 'SQLAlchemy'
    instance" — seen as suite-wide auth 500s under full-directory runs).

    Three recovery cases handled here:
    * ``extensions.db`` reads as a mock — either a patch started in fixture
      setup is still active during autouse teardown (its own patcher will
      also restore, harmlessly), or a nested-patch interleave wrote back a
      stale mock after the outer context-manager restored (pytest-mock's
      ``stopall`` runs after fixture-context exits). Re-pointing the
      attribute at the pristine import-time instance keeps the invariant
      ``extensions.db is db`` at every test boundary.
    * a ``services.*`` module's ``db`` drifted from the pristine instance
      (e.g. bound under a mock or a stale reload) — rebind it.
    * a ``routes.*`` module's ``db`` drifted the same way (e.g.
      ``routes.owner.tenants.db`` left as a MagicMock by an interleaved
      ``mocker.patch`` in owner-route fixtures, which silently turns later
      ``db.session.commit`` failure-path tests into false 200s) — rebind it.
    """
    import sys
    from unittest.mock import MagicMock, NonCallableMock

    polluted_types = (MagicMock, NonCallableMock)
    real_db = db
    if isinstance(real_db, polluted_types):
        return

    ext_mod = sys.modules.get("extensions")
    if ext_mod is not None and getattr(ext_mod, "db", None) is not real_db:
        ext_mod.db = real_db

    for mod_name, mod in list(sys.modules.items()):
        if not (mod_name.startswith("services.") or mod_name.startswith("routes.")):
            continue
        if mod is None or not hasattr(mod, "db"):
            continue
        bound = mod.db
        if bound is not real_db or isinstance(bound, polluted_types):
            mod.db = real_db


def _restore_polluted_service_class_methods():
    """Restore service class methods when leaked patches replaced them with mocks."""
    from unittest.mock import MagicMock, Mock, NonCallableMock

    polluted_types = (MagicMock, Mock, NonCallableMock)
    specs = (
        (
            "services.analytics_service",
            "AnalyticsService",
            (
                "get_customer_insights",
                "get_sales_insights",
                "get_product_performance",
                "get_forecasting_data",
                "get_daily_stats",
                "get_revenue_by_period",
                "get_payment_method_stats",
                "get_customer_behavior",
                "get_package_performance",
                "predict_revenue",
            ),
        ),
    )
    for mod_name, cls_name, method_names in specs:
        import importlib

        mod = importlib.import_module(mod_name)
        cls = getattr(mod, cls_name)
        if any(isinstance(getattr(cls, name, None), polluted_types) for name in method_names):
            importlib.reload(mod)

    for name, original in _LOGGING_CORE_ORIGINALS.items():
        current = getattr(LoggingCore, name, None)
        if isinstance(current, polluted_types):
            setattr(LoggingCore, name, original)


@pytest.fixture(autouse=True)
def auto_cleanup_isolation(app):
    """Force a clean DB + Flask session slate before and after every test."""
    from flask import session

    def _restore_real_db_session():
        with app.app_context():
            ext = app.extensions.get("sqlalchemy")
            if ext is None:
                return
            if _session_is_polluted(db.session):
                object.__setattr__(
                    db,
                    "session",
                    ext._make_scoped_session(getattr(ext, "_session_options", {})),
                )

    def _scrub_db():
        with app.app_context():
            _restore_real_db_session()
            with contextlib.suppress(Exception):
                db.session.rollback()
            with contextlib.suppress(Exception):
                db.session.expire_all()
            with contextlib.suppress(Exception):
                db.session.remove()
            # Ensure identity map fully cleared after rollback
            with app.app_context(), contextlib.suppress(Exception):
                db.session.expire_all()

    def _scrub_flask_session():
        try:
            with app.test_request_context():
                session.clear()
        except Exception:
            pass

    def _scrub_flask_g():
        """Clear flask.g (the app-context global proxy) between tests.

        The session-scoped ``app`` fixture keeps a single app context alive
        across the whole pytest run, so attributes set on ``flask.g`` by one
        test (e.g. ``g.active_tenant_id = 5``) leak into every subsequent
        test. Reach the current app context via the underlying ContextVar so
        we wipe the OUTER context's globals dict rather than a freshly
        pushed nested one.
        """
        try:
            import flask as _flask

            _ctx = _flask.globals._cv_app.get(None)
            if _ctx is not None:
                _ctx.g.__dict__.clear()
        except Exception:
            pass

    def _restore_app_logger():
        import logging

        with app.app_context():
            logger = getattr(app, "logger", None)
            if isinstance(logger, MagicMock):
                app.logger = logging.getLogger(app.import_name)

    _scrub_db()
    _scrub_flask_g()
    _restore_polluted_model_queries()
    _resync_service_model_bindings()
    _resync_service_db_bindings()
    _restore_polluted_service_class_methods()
    yield
    _scrub_db()
    _scrub_flask_session()
    _scrub_flask_g()
    _restore_app_logger()
    _restore_polluted_model_queries()
    _resync_service_model_bindings()
    _resync_service_db_bindings()
    _restore_polluted_service_class_methods()


@pytest.fixture(autouse=True)
def _reset_rate_limiter(app):
    """Prevent in-memory rate-limit counters from accumulating across tests."""
    from extensions import limiter

    def _clear():
        with app.app_context(), contextlib.suppress(Exception):
            limiter.reset()

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _restore_session_app_config(app):
    """Prevent session-scoped app config mutations from leaking across tests."""
    snapshot = {
        key: app.config.get(key)
        for key in (
            "DEBUG",
            "APP_ENV",
            "CORS_ORIGINS",
            "PORT",
            "CLIENT_ERROR_TRUSTED_ORIGINS",
            "ENABLE_MWAC",
            "ENABLE_LANDED_COST_CAPITALIZATION",
            "ENABLE_DYNAMIC_GL_MAPPING",
        )
    }
    yield
    for key, value in snapshot.items():
        app.config[key] = value


@pytest.fixture
def client(app):
    test_client = app.test_client()
    yield test_client
    try:
        with test_client.session_transaction() as sess:
            sess.clear()
    except Exception:
        pass


@pytest.fixture
def db_session(app):
    """Yield the scoped session wrapped in a savepoint (nested transaction).

    Uses ``session.begin_nested()`` so that any test that calls ``commit()``
    only releases the savepoint — the outer transaction remains uncommitted,
    preventing state leakage between tests.  Teardown rolls back and removes
    the session, restoring a clean slate for the next test.
    """
    with app.app_context():
        session = db.session
        try:
            session.rollback()
        except Exception:
            session.remove()
            session = db.session
        with contextlib.suppress(Exception):
            session.expire_all()
        try:
            nested = session.begin_nested()
        except Exception:
            # Connection may have been invalidated between tests; purge the
            # stale session and start fresh.
            session.remove()
            session = db.session
            nested = session.begin_nested()
        try:
            yield session
        finally:
            try:
                if nested.is_active:
                    nested.rollback()
            except Exception:
                pass
            with contextlib.suppress(Exception):
                session.rollback()
            with contextlib.suppress(Exception):
                session.remove()


@pytest.fixture
def runner(app):
    return app.test_cli_runner()


@pytest.fixture
def sample_tenant(db_session):
    import uuid

    from models import Tenant

    unique = str(uuid.uuid4())[:8]
    tenant = Tenant(
        name=f"Test Company {unique}",
        name_ar="شركة تجربة",
        slug=f"test-company-{unique}",
        email=f"test-{unique}@example.com",
        phone_1="0500000000",
        country="AE",
        subscription_plan="basic",
        default_currency="AED",
        base_currency="AED",
        vat_country="AE",  # stored 5.00 is the AE statutory rate, not a custom one
    )
    db_session.add(tenant)
    db_session.commit()
    db_session.refresh(tenant)
    # Production provisions the GL chart for every new tenant at onboarding
    # (utils/system_init.py); tests that post GL entries must see the same
    # chart or the resolver correctly refuses to invent account codes.
    from services.gl_service import GLService
    from utils.tenanting import without_tenant_scope

    with without_tenant_scope():
        GLService.ensure_core_accounts(tenant_id=tenant.id)
    db_session.commit()
    tenant.is_active = True
    tenant.is_suspended = False
    tenant.suspension_reason = None
    tenant.enable_tax = True
    db_session.commit()
    return tenant


@pytest.fixture
def sample_permissions(db_session):
    """Create all commonly needed permissions for tests (idempotent)."""
    from models import Permission

    codes = [
        "admin",
        "view_reports",
        "view_ledger",
        "manage_sales",
        "manage_purchases",
        "manage_expenses",
        "manage_payroll",
        "manage_payments",
        "manage_products",
        "manage_customers",
        "manage_suppliers",
        "manage_inventory",
        "manage_warehouse",
    ]
    existing = {p.code: p for p in Permission.query.all()}
    perms = []
    for code in codes:
        p = existing.get(code)
        if p is None:
            p = Permission(code=code, name=code, name_ar=code, category="test")
            db_session.add(p)
        perms.append(p)
    db_session.commit()
    return perms


@pytest.fixture
def sample_role(db_session, sample_permissions):
    from models import Role

    # Reuse existing super_admin role to avoid unique constraint violation
    role = db_session.query(Role).filter_by(slug="super_admin").first()
    if not role:
        role = Role(
            name="Super Admin",
            slug="super_admin",
            is_active=True,
        )
        db_session.add(role)

    # The permissions have to be (re)attached on every call, not only when the
    # role is first created. This role is shared: anything that needs to satisfy
    # admin_required has to reuse the one row that name/slug "super_admin", and
    # a test that replaces that row's permissions - deliberately, to prove the
    # guard reads the role and not the permission table - silently strips them
    # from every sample_user built afterwards. That shows up far away as a 403
    # where a 500 was expected, and only when the whole suite runs in one
    # order. Union rather than replace, so a caller that deliberately added more
    # does not lose them.
    missing = [p for p in sample_permissions if p not in role.permissions]
    if missing or not role.id:
        for permission in missing:
            role.permissions.append(permission)
        db_session.add(role)
        db_session.commit()
    return role


@pytest.fixture
def sample_branch(db_session, sample_tenant):
    """Creates a sample branch for a tenant."""
    import uuid

    from models import Branch

    unique = str(uuid.uuid4())[:8]
    branch = Branch(
        tenant_id=sample_tenant.id,
        name=f"Main Branch {unique}",
        code=f"BR{unique[:4].upper()}",
        is_active=True,
        is_main=True,
    )
    db_session.add(branch)
    db_session.commit()
    return branch


@pytest.fixture
def sample_user(db_session, sample_tenant, sample_role, sample_branch):
    import uuid

    from models import User

    unique = str(uuid.uuid4())[:8]
    # For super_admin/global roles, don't assign branch_id so they can access all branches
    branch_id = None if sample_role.slug in ("super_admin", "owner", "developer") else sample_branch.id
    user = User(
        username=f"testuser-{unique}",
        email=f"user-{unique}@example.com",
        full_name="Test User",
        tenant_id=sample_tenant.id,
        role_id=sample_role.id,
        branch_id=branch_id,
    )
    user.set_password("password123")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def sample_owner(db_session):
    import uuid

    from models import Role, Tenant, User

    unique = str(uuid.uuid4())[:8]
    tenant = Tenant(
        name=f"Owner Co {unique}",
        name_ar="شركة المالك",
        slug=f"owner-co-{unique}",
        email=f"owner-{unique}@example.com",
        country="AE",
        subscription_plan="basic",
    )
    db_session.add(tenant)
    db_session.commit()
    # Reuse existing owner role to avoid unique constraint violation
    role = db_session.query(Role).filter_by(slug="owner").first()
    if not role:
        role = Role(name="Owner", slug="owner", is_active=True)
        db_session.add(role)
        db_session.commit()
    user = User(
        username=f"owner-{unique}",
        email=f"owner-{unique}@example.com",
        full_name="Platform Owner",
        tenant_id=None,
        role_id=role.id,
        is_owner=True,
    )
    user.set_password("password123")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def auth_client(client, sample_user):
    """A logged-in test client for tenant users via actual login."""
    with client:
        _resp = client.post(
            "/auth/login",
            data={
                "username": sample_user.username,
                "password": "password123",
            },
            follow_redirects=True,
        )
    return client


@pytest.fixture
def owner_client(client, sample_owner):
    """A logged-in test client for platform owner via actual login."""
    with client:
        _resp = client.post(
            "/auth/login",
            data={
                "username": sample_owner.username,
                "password": "password123",
            },
            follow_redirects=True,
        )
    return client


@pytest.fixture
def sample_supplier(db_session, sample_tenant):
    from models import Supplier

    supplier = Supplier(
        tenant_id=sample_tenant.id,
        name="Test Supplier",
        email="supplier@test.com",
        phone="0555000000",
    )
    db_session.add(supplier)
    db_session.commit()
    return supplier


@pytest.fixture
def sample_customer(db_session, sample_tenant):
    from models import Customer

    customer = Customer(
        tenant_id=sample_tenant.id,
        name="Test Customer",
        email="customer@test.com",
        phone="0555000001",
    )
    db_session.add(customer)
    db_session.commit()
    return customer


@pytest.fixture
def sample_purchase(db_session, sample_tenant, sample_supplier, sample_user):
    from datetime import datetime
    from decimal import Decimal

    from models import Purchase

    p = Purchase(
        tenant_id=sample_tenant.id,
        purchase_number="PUR-TEST-001",
        supplier_id=sample_supplier.id,
        supplier_name="Test Supplier",
        purchase_date=datetime.now(UTC),
        user_id=sample_user.id,
        subtotal=Decimal("100.000"),
        total_amount=Decimal("105.000"),
        amount=Decimal("105.000"),
        amount_aed=Decimal("105.000"),
        currency="AED",
    )
    db_session.add(p)
    db_session.commit()
    return p


@pytest.fixture
def sample_expense_category(db_session, sample_tenant):
    from models import ExpenseCategory

    cat = ExpenseCategory(tenant_id=sample_tenant.id, name="Utilities")
    db_session.add(cat)
    db_session.commit()
    return cat


@pytest.fixture
def sample_expense(db_session, sample_tenant, sample_expense_category, sample_user):
    from datetime import datetime
    from decimal import Decimal

    from models import Expense

    e = Expense(
        tenant_id=sample_tenant.id,
        expense_number="EXP-TEST-001",
        category_id=sample_expense_category.id,
        description="Test expense",
        expense_date=datetime.now(UTC),
        user_id=sample_user.id,
        amount=Decimal("500.000"),
        amount_aed=Decimal("500.000"),
        payment_method="cash",
    )
    db_session.add(e)
    db_session.commit()
    return e


@pytest.fixture
def sample_employee(db_session, sample_tenant):
    from models import Employee

    emp = Employee(
        tenant_id=sample_tenant.id,
        name="Test Employee",
        basic_salary=5000,
    )
    db_session.add(emp)
    db_session.commit()
    return emp


@pytest.fixture
def sample_payroll_transaction(db_session, sample_tenant, sample_employee):
    from decimal import Decimal

    from models import PayrollTransaction

    pt = PayrollTransaction(
        tenant_id=sample_tenant.id,
        employee_id=sample_employee.id,
        month=6,
        year=2026,
        basic_amount=Decimal("5000.00"),
        net_salary=Decimal("5000.00"),
        status="paid",
    )
    db_session.add(pt)
    db_session.commit()
    return pt


@pytest.fixture
def sample_cheque(db_session, sample_tenant):
    from datetime import date
    from decimal import Decimal

    from models import Cheque

    ch = Cheque(
        tenant_id=sample_tenant.id,
        cheque_number="CHQ-TEST-001",
        cheque_bank_number="BNK-001",
        cheque_type="incoming",
        bank_name="Test Bank",
        amount=Decimal("10000.00"),
        amount_aed=Decimal("10000.00"),
        issue_date=date.today(),
        due_date=date.today(),
    )
    db_session.add(ch)
    db_session.commit()
    return ch


@pytest.fixture
def sample_sale(db_session, sample_tenant, sample_customer, sample_user):
    from datetime import datetime
    from decimal import Decimal

    from models import Sale

    s = Sale(
        tenant_id=sample_tenant.id,
        sale_number="SAL-TEST-001",
        customer_id=sample_customer.id,
        seller_id=sample_user.id,
        sale_date=datetime.now(UTC),
        subtotal=Decimal("200.000"),
        total_amount=Decimal("210.000"),
        amount=Decimal("210.000"),
        amount_aed=Decimal("210.000"),
        balance_due=Decimal("210.000"),
        currency="AED",
    )
    db_session.add(s)
    db_session.commit()
    return s


@pytest.fixture
def sample_warehouse(db_session, sample_tenant, sample_branch):
    from models import Warehouse

    w = Warehouse(
        tenant_id=sample_tenant.id,
        branch_id=sample_branch.id,
        name="Main Warehouse",
        name_ar="المستودع الرئيسي",
        is_active=True,
    )
    db_session.add(w)
    db_session.commit()
    return w


@pytest.fixture
def sample_product(db_session, sample_tenant, sample_warehouse):
    from decimal import Decimal

    from models import Product

    p = Product(
        tenant_id=sample_tenant.id,
        name="Test Product",
        sku="SKU-TEST-001",
        cost_price=Decimal("50.000"),
        regular_price=Decimal("100.000"),
        current_stock=Decimal("100.000"),
    )
    db_session.add(p)
    db_session.commit()
    return p


@pytest.fixture
def sample_product_with_stock(db_session, sample_tenant, sample_warehouse):
    """Create a product with real stock via StockService."""
    from decimal import Decimal

    from models import Product
    from services.stock_service import StockService

    p = Product(
        tenant_id=sample_tenant.id,
        name="Stocked Product",
        sku="SKU-STOCK-001",
        cost_price=Decimal("50.000"),
        regular_price=Decimal("100.000"),
    )
    db_session.add(p)
    db_session.commit()
    StockService.add_stock(p.id, 100, warehouse_id=sample_warehouse.id)
    db_session.commit()  # Commit the stock movement before refreshing
    db_session.refresh(p)
    return p


@pytest.fixture
def sample_gl_accounts(db_session, sample_tenant, app):
    """Ensure core chart of accounts exists for the tenant.

    GLService.ensure_core_accounts covers both halves - GLTreeBuilder.build for
    the accounts and GLService.ensure_gl_mappings for the concept rows when
    dynamic GL mapping is on - so the previous second call into
    GLAccountingSetupService was redundant seeding off the same
    GL_MODULE_DEFINITIONS source.
    """
    from services.gl_service import GLService
    from utils.tenanting import without_tenant_scope

    with app.app_context():
        with without_tenant_scope():
            GLService.ensure_core_accounts(tenant_id=sample_tenant.id)
        db_session.commit()
    return sample_tenant


@pytest.fixture
def sample_currency_aed(db_session, sample_tenant):
    """Ensure AED currency exists."""
    from models import Currency

    c = Currency.query.filter_by(code="AED").first()
    if not c:
        c = Currency(
            code="AED",
            name="UAE Dirham",
            name_ar="درهم إماراتي",
            symbol="د.إ",
            rate_to_base=1,
        )
        db_session.add(c)
        db_session.commit()
    return c


@pytest.fixture
def logged_in_client(client, sample_user):
    """A test client authenticated as sample_user via real login."""
    client.post(
        "/auth/login",
        data={"username": sample_user.username, "password": "password123"},
        follow_redirects=True,
    )
    return client


# ─── External Service Mocks ───


@pytest.fixture(autouse=True)
def _mock_hardware_agent():
    """Mock the POS hardware agent HTTP calls to avoid connection timeouts."""
    from unittest.mock import MagicMock, patch

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"success": True, "data": {}}

    with patch("requests.post", return_value=mock_response) as mock_post:
        yield mock_post


@pytest.fixture(autouse=True)
def _mock_redis_backplane():
    """Mock Redis backplane for SSE to avoid connection timeouts."""
    from unittest.mock import patch

    fake_redis = fakeredis.FakeRedis(decode_responses=True)
    with patch("redis.Redis", return_value=fake_redis):
        with patch("redis.from_url", return_value=fake_redis):
            yield fake_redis
