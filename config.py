import logging
import os
import re
import socket
from datetime import timedelta
from typing import Any

from dotenv import load_dotenv

from utils.regional_defaults import (
    FALLBACK_COUNTRY,
    FALLBACK_CURRENCY,
    FALLBACK_TIMEZONE,
    FALLBACK_VAT_COUNTRY,
)

basedir = os.path.abspath(os.path.dirname(__file__))
instance_dir = os.path.join(basedir, "instance")


def _init_env():
    """Load .env and ensure instance directory exists. Called once from create_app()."""
    load_dotenv(os.path.join(basedir, ".env"))
    os.makedirs(instance_dir, exist_ok=True)


# Load .env *before* the Config class body below is evaluated.
#
# The class reads os.environ directly in its body (APP_ENV, DEBUG,
# SQLALCHEMY_DATABASE_URI, OWNER_PASSWORD, ...), and a class body runs at import
# time. When this call only happened from create_app(), importing config built
# Config from an environment that did not yet contain anything from .env, so
# every one of those settings silently fell back to its default: APP_ENV
# "production", OWNER_PASSWORD "", and whatever DATABASE_URL the shell happened
# to carry. Nothing raised, so the app came up looking configured while ignoring
# the operator's .env entirely - which is how a from-scratch boot ended with 168
# tables and zero seeded rows, the owner account impossible to create, and a
# login that no credential could satisfy.
#
# _init_env stays callable and is still invoked from create_app(); it is
# idempotent (load_dotenv does not overwrite, makedirs uses exist_ok), so calling
# it twice is harmless.
_init_env()


# The persistent root.
#
# On a platform that deploys the application from an image (Render, Docker, a
# container) the application directory is EPHEMERAL: every file written there
# is gone on the next redeploy and on every restart. That used to take the
# daily backups (instance/backups) and every uploaded file - tenant logos,
# product photos, store logos - with it. Point DATA_DIR at an attached disk
# (Render mounts it at /data) and those live on the disk instead.
def resolve_data_dir(env=None, default=None):
    """The persistent root: DATA_DIR when set, the instance dir otherwise."""
    env = os.environ if env is None else env
    return (env.get("DATA_DIR") or "").strip() or (default or instance_dir)


def resolve_upload_root(env=None):
    """The root the upload tree is stored under.

    The layout mirrors the static folder ("uploads/tenants/<id>/...",
    "uploads/store_logos/..."), so the path stored in the database and the
    /static/... URL that serves it stay the same whether the tree lives on
    the application disk or on the persistent one.
    """
    env = os.environ if env is None else env
    configured = (env.get("UPLOAD_ROOT") or "").strip()
    if configured:
        return configured
    if (env.get("DATA_DIR") or "").strip():
        return resolve_data_dir(env)
    return os.path.join(basedir, "static")


DATA_DIR = resolve_data_dir()
UPLOAD_ROOT = resolve_upload_root()
BACKUP_DIR = os.path.join(DATA_DIR, "backups")


def _redis_available(host: str = "localhost", port: int = 6379, timeout: float = 0.5) -> bool:
    """Check if Redis is reachable without importing redis library."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(b"PING\r\n")
            response = sock.recv(1024)
            return b"PONG" in response or b"+PONG" in response
    except OSError:
        return False


def _bool(v: str | None, default: bool = False) -> bool:
    """Convert string to boolean"""
    s = (v if v is not None else str(default)).strip().lower()
    return s in ("true", "1", "yes", "y")


# One source of truth for environment classification. An unrecognised value
# is *never* quietly treated as non-production: ``assert_production_sanity``
# refuses to boot with one.
_KNOWN_APP_ENVS = frozenset({"production", "prod", "development", "dev", "test", "testing", "staging"})
_PRODUCTION_APP_ENVS = frozenset({"production", "prod"})
_DEV_SECRETS = frozenset(
    {
        "dev-secret-key-not-for-production",
        "dev-secret-key",
        "secret-key",
        "secret",
        "changeme",
        "not-a-secret",
    }
)

# Database names that must never back a production instance. Production is
# protected by credentials, permissions and connection guards, not by name
# alone; this list is defense-in-depth. The dedicated production database is
# ``azad_full2026_prod`` and is NOT in this set. ``postgres``/``template0``/
# ``template1`` are PostgreSQL system databases and must never hold app data.
_PRODUCTION_BLOCKED_DB_NAMES = frozenset(
    {
        "azad_uae",
        "azad_uae_test",
        "azad_ops_audit",
        "azad_test",
        "azad_mig_test",
        "azad_full2026",
        "azad_full2026_test",
        "azad_full2026_testing",
        "postgres",
        "template0",
        "template1",
        "liberapay",
    }
)

# Default development fallback built into ``Config``. Production must supply
# ``DATABASE_URL`` explicitly; this value must never silently back production.
_DEV_DATABASE_URL_FALLBACK = "postgresql+psycopg2://postgres@localhost:5432/azad_uae"


def _db_name_from_uri(uri: str) -> str:
    """Best-effort database name extraction from a SQLAlchemy URL."""
    from urllib.parse import unquote, urlparse

    try:
        path = urlparse(str(uri)).path or ""
    except Exception:
        return ""
    return unquote(path.lstrip("/").split("/")[0]).strip().lower()


def _normalize_app_env(value) -> str:
    return str(value or "").strip().lower()


def _is_production(env_value=None) -> bool:
    """Shared production predicate; trims and lower-cases APP_ENV."""
    if env_value is None:
        env_value = os.environ.get("APP_ENV") or os.environ.get("FLASK_ENV") or "production"
    return _normalize_app_env(env_value) in _PRODUCTION_APP_ENVS


def _int(env_name: str, default: int) -> int:
    """Get integer from environment"""
    try:
        return int(os.environ.get(env_name, str(default)))
    except Exception:
        return default


def _float(env_name: str, default: float) -> float:
    """Get float from environment"""
    try:
        return float(os.environ.get(env_name, str(default)))
    except Exception:
        return default


def ai_orm_listeners_enabled() -> bool:
    """
    Register SQLAlchemy AI/neural ORM listeners (file I/O, learning, full-table scans).

    Explicit AI_ORM_LISTENERS_ENABLED overrides defaults.
    Default: off (safe). Requires explicit env var to enable.
    """
    explicit = os.environ.get("AI_ORM_LISTENERS_ENABLED")
    if explicit is not None:
        return _bool(explicit)
    return False


class Config:
    """Application Configuration"""

    FLASK_APP = os.environ.get("FLASK_APP", "app:create_app")
    APP_ENV = os.environ.get("APP_ENV", os.environ.get("FLASK_ENV", "production"))
    DEBUG = _bool(os.environ.get("DEBUG"))

    # SQLAlchemy AI/neural listeners (models/events.py) — off in production by default
    AI_ORM_LISTENERS_ENABLED = ai_orm_listeners_enabled()

    SECRET_KEY = os.environ.get("SECRET_KEY", "")

    HOST = os.environ.get("HOST", "0.0.0.0")  # nosec B104
    PORT = _int("PORT", 5000)

    # Flask-WTF has no WTF_CSRF_EXEMPT_LIST setting: the old list was a no-op
    # that made three JSON calculators *look* exempt while they were still
    # CSRF-protected. Routes that really need an exemption declare it with
    # ``@csrf.exempt`` next to the route (see routes/api.py, stock_sync.py).

    _db_uri = os.environ.get("DATABASE_URL") or _DEV_DATABASE_URL_FALLBACK

    # Handle PythonAnywhere specific postgres URL format if needed
    if _db_uri.startswith("postgres://"):
        _db_uri = _db_uri.replace("postgres://", "postgresql+psycopg2://", 1)
    if _db_uri.startswith("postgresql://"):
        _db_uri = _db_uri.replace("postgresql://", "postgresql+psycopg2://", 1)

    SQLALCHEMY_DATABASE_URI = _db_uri
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ISOLATION_LEVEL = "REPEATABLE READ"
    SQLALCHEMY_ENGINE_OPTIONS: dict[str, Any] = {
        "pool_pre_ping": True,
        "pool_recycle": 1800,
    }

    if _db_uri.startswith("postgresql"):
        SQLALCHEMY_ENGINE_OPTIONS["pool_size"] = 10
        SQLALCHEMY_ENGINE_OPTIONS["max_overflow"] = 20
        # The session timezone is pinned to UTC, and it is not a cosmetic
        # choice. The models store UTC-aware instants, but the columns were
        # created naive (``timestamp without time zone``), so PostgreSQL renders
        # an aware value into the *session* timezone: on a server that does not
        # run on UTC, every timestamp the app writes is the local time wearing
        # a UTC label. Revision f3a9c1e5b2d8 then reads those legacy values
        # back as UTC, which moves every timestamp in a populated database by
        # the server's UTC offset - and a row near midnight moves to a different
        # accounting day. Pinning the session to UTC makes the app's writes
        # and the migration's reading agree, on any server.
        SQLALCHEMY_ENGINE_OPTIONS["connect_args"] = {
            "options": "-c statement_timeout=30000 -c timezone=UTC",
        }

    SQLALCHEMY_BINDS = {}
    if _db_uri.startswith("postgresql"):
        SQLALCHEMY_BINDS["reporting"] = f"{_db_uri}?options=-c statement_timeout=60000 -c timezone=UTC"

    SQLALCHEMY_ECHO = False

    JSON_AS_ASCII = False
    JSON_SORT_KEYS = False

    COMPRESS_MIMETYPES = [
        "text/html",
        "text/css",
        "text/xml",
        "text/plain",
        "application/json",
        "application/javascript",
        "application/xml",
        "application/xhtml+xml",
    ]
    COMPRESS_LEVEL = 6
    COMPRESS_MIN_SIZE = 500
    COMPRESS_ALGORITHM = "gzip"

    SESSION_COOKIE_NAME = "azad_session"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = not DEBUG
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SECURE = not DEBUG
    REMEMBER_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_DURATION = timedelta(days=_int("REMEMBER_DAYS", 14))
    PERMANENT_SESSION_LIFETIME = timedelta(hours=_int("SESSION_HOURS", 12))

    MAX_CONTENT_LENGTH = _int("MAX_CONTENT_LENGTH_MB", 16) * 1024 * 1024
    ALLOWED_UPLOAD_EXTENSIONS = {
        "images": {".jpg", ".jpeg", ".png", ".gif", ".webp"},
        "documents": {".pdf", ".xlsx", ".xls", ".csv"},
    }

    MAX_LOGIN_ATTEMPTS = _int("MAX_LOGIN_ATTEMPTS", 5)
    LOGIN_BLOCK_DURATION = _int("LOGIN_BLOCK_DURATION_MINUTES", 15) * 60

    WTF_CSRF_ENABLED = _bool(os.environ.get("WTF_CSRF_ENABLED"), True)
    WTF_CSRF_TIME_LIMIT = 3600

    # Shared secret for the platform cron endpoints (subscription lifecycle:
    # detect expiring tenants, remind them, suspend the ones that did not
    # pay). The route reads this key; without it configured the endpoint
    # answered 503 and the cron never ran at all.
    CRON_SECRET = os.environ.get("CRON_SECRET", "")
    # Carrier IPNs are machine clients: require a shared secret so an
    # anonymous caller cannot flip any tenant's delivery status.
    CARRIER_WEBHOOK_SECRET = os.environ.get("CARRIER_WEBHOOK_SECRET", "")

    CORS_ORIGINS = os.environ.get("CORS_ORIGINS", "http://localhost:5000,http://127.0.0.1:5000").split(",")
    if "*" in CORS_ORIGINS:
        raise ValueError("CORS_ORIGINS must not contain '*' with credentials enabled.")
    CORS_SUPPORTS_CREDENTIALS = True

    RATELIMIT_ENABLED = _bool(os.environ.get("RATELIMIT_ENABLED"), True)
    RATELIMIT_DEFAULT = "100000 per hour"
    # Prefer explicit RATELIMIT_STORAGE_URI; otherwise fall back to REDIS_URL when
    # the deployment provides one AND Redis is actually reachable — a dead Redis
    # here turns every rate-limited request into a 500 (ConnectionError).
    _ratelimit_storage = os.environ.get("RATELIMIT_STORAGE_URI")
    if _ratelimit_storage:
        RATELIMIT_STORAGE_URI = _ratelimit_storage
    elif os.environ.get("REDIS_URL") and _redis_available():
        RATELIMIT_STORAGE_URI = os.environ["REDIS_URL"]
    else:
        RATELIMIT_STORAGE_URI = "memory://"
    RATELIMIT_LOGIN = "1000 per hour;100 per minute"
    RATELIMIT_API = "600 per hour;10 per second"

    # Proxy headers are attacker-controlled unless a real reverse proxy is
    # known to overwrite them. Trust zero hops by default; an operator behind
    # a trusted proxy opts in explicitly with the exact number of hops.
    TRUSTED_PROXY_X_FOR = max(0, _int("TRUSTED_PROXY_X_FOR", 0))
    TRUSTED_PROXY_X_HOST = max(0, _int("TRUSTED_PROXY_X_HOST", 0))
    TRUSTED_PROXY_X_PREFIX = max(0, _int("TRUSTED_PROXY_X_PREFIX", 0))

    # Explicit, auditable opt-in for promoting a pre-existing (possibly
    # tenant-scoped) user to platform owner during first-run bootstrap.
    ALLOW_PROMOTE_EXISTING_OWNER = _bool(os.environ.get("ALLOW_PROMOTE_EXISTING_OWNER"), False)

    REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    _env_cache_type = os.environ.get("CACHE_TYPE", "")
    if _env_cache_type:
        CACHE_TYPE = _env_cache_type
    elif _redis_available():
        CACHE_TYPE = "redis"
    else:
        CACHE_TYPE = "null"
    # Null cache outside production is intentional (tests/dev boots); production keeps the warning
    CACHE_NO_NULL_WARNING = CACHE_TYPE == "null" and not _is_production(APP_ENV)
    CACHE_REDIS_URL = os.environ.get("CACHE_REDIS_URL", REDIS_URL)
    CACHE_DEFAULT_TIMEOUT = _int("CACHE_DEFAULT_TIMEOUT", 300)
    CACHE_KEY_PREFIX = "azad"
    # redis-py 8 defaults to RESP3 (HELLO command) which older servers reject;
    # pin RESP2 so the cache client works with legacy Redis versions.
    CACHE_OPTIONS = {"protocol": 2}

    CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", REDIS_URL)
    CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", REDIS_URL)

    # Regional fallbacks — single source of truth: utils/regional_defaults.py
    DEFAULT_CURRENCY = FALLBACK_CURRENCY
    DEFAULT_COUNTRY = FALLBACK_COUNTRY
    DEFAULT_VAT_COUNTRY = FALLBACK_VAT_COUNTRY

    # --- Feature Flags (Accounting Modernization) ---
    # When False (default): legacy hardcoded GL code lookups remain active.
    ENABLE_DYNAMIC_GL_MAPPING = _bool(os.environ.get("ENABLE_DYNAMIC_GL_MAPPING"), True)

    # When False: stock valuation uses Last Purchase Cost.
    ENABLE_MWAC = _bool(os.environ.get("ENABLE_MWAC"), True)

    # When False: freight/customs/insurance are expensed directly to P&L.
    ENABLE_LANDED_COST_CAPITALIZATION = _bool(os.environ.get("ENABLE_LANDED_COST_CAPITALIZATION"), True)

    # When False: exchange rates are not locked on posted documents.
    ENABLE_ONLINE_EXCHANGE_RATE_FALLBACK = _bool(os.environ.get("ENABLE_ONLINE_EXCHANGE_RATE_FALLBACK"))

    # When False: stock-to-GL reconciliation dashboards are hidden.
    ENABLE_ADVANCED_RECONCILIATION = _bool(os.environ.get("ENABLE_ADVANCED_RECONCILIATION"))

    # When False: treasury dashboard and liquidity reports are hidden.
    ENABLE_TREASURY = _bool(os.environ.get("ENABLE_TREASURY"), True)

    # When False: regional tax/invoice engines are disabled.
    ENABLE_LOCALIZATION_FRAMEWORK = _bool(os.environ.get("ENABLE_LOCALIZATION_FRAMEWORK"))

    # When False: load tests and regression suites are skipped in CI.
    ENABLE_LOAD_TESTING = _bool(os.environ.get("ENABLE_LOAD_TESTING"))
    ENABLE_FULL_REGRESSION = _bool(os.environ.get("ENABLE_FULL_REGRESSION"))

    # CSP hardening: when True, inline scripts/styles must carry a request nonce
    # and 'unsafe-inline' is removed from script-src/style-src.
    # Default True now that Phase 1e has tagged all inline blocks.
    CSP_STRICT = _bool(os.environ.get("CSP_STRICT"), True)

    CURRENCY_API_PROVIDER = os.environ.get("CURRENCY_API_PROVIDER", "exchangerate-api")
    CURRENCY_API_KEY = os.environ.get("CURRENCY_API_KEY", "")
    CURRENCY_API_URL = os.environ.get("CURRENCY_API_URL", "https://v6.exchangerate-api.com/v6/{api_key}/latest/{base}")

    CURRENCY_API_FALLBACKS = [
        "https://api.exchangerate-api.com/v4/latest/{base}",
        "https://open.er-api.com/v6/latest/{base}",
        "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/{base_lower}.json",
        "https://api.freecurrencyapi.com/v1/latest?base_currency={base}",
        "https://api.frankfurter.dev/v1/latest?base={base}",
    ]

    CURRENCY_CACHE_TIMEOUT = _int("CURRENCY_CACHE_TIMEOUT", 3600)

    CURRENCY_ONLINE_CACHE_TIMEOUT = _int("CURRENCY_ONLINE_CACHE_TIMEOUT", 43200)

    CURRENCY_API_TIMEOUT = _int("CURRENCY_API_TIMEOUT", 5)

    COMPANY_NAME = os.environ.get("COMPANY_NAME", "AZAD Intelligent Systems")
    COMPANY_NAME_AR = os.environ.get("COMPANY_NAME_AR", "شركة أزاد للأنظمة الذكية")
    COMPANY_ADDRESS = os.environ.get("COMPANY_ADDRESS", "فلسطين - رام الله | Palestine - Ramallah")
    COMPANY_ADDRESS_EN = os.environ.get("COMPANY_ADDRESS_EN")
    if not COMPANY_ADDRESS_EN:
        if "|" in COMPANY_ADDRESS:
            _parts = [p.strip() for p in COMPANY_ADDRESS.split("|") if p.strip()]
            if _parts:
                COMPANY_ADDRESS_EN = min(_parts, key=lambda s: len(re.findall(r"[\u0600-\u06FF]", s)))
            else:
                COMPANY_ADDRESS_EN = COMPANY_ADDRESS
        else:
            COMPANY_ADDRESS_EN = COMPANY_ADDRESS
    COMPANY_PHONE = os.environ.get("COMPANY_PHONE", "+971500000000")
    COMPANY_PHONE_2 = os.environ.get("COMPANY_PHONE_2", "")
    COMPANY_EMAIL = os.environ.get("COMPANY_EMAIL", "company@example.com")
    COMPANY_WEBSITE = os.environ.get("COMPANY_WEBSITE", "https://azadsystems.com")
    COMPANY_WHATSAPP = os.environ.get("COMPANY_WHATSAPP", "+971500000000")
    COMPANY_TAX_NUMBER = os.environ.get("COMPANY_TAX_NUMBER", "")
    COMPANY_LOGO = os.environ.get("COMPANY_LOGO", "assets/platform/azad/logos/logo.png")

    DEVELOPER_NAME_AR = os.environ.get("DEVELOPER_NAME_AR", "شركة أزاد للأنظمة الذكية")
    DEVELOPER_NAME = os.environ.get("DEVELOPER_NAME", "AZAD Intelligent Systems")
    _dev_credit = "تطوير وبرمجة: م. أحمد غنام | Developed by Eng. Ahmad Ghannam — AZAD Intelligent Systems"
    DEVELOPER_CREDIT = os.environ.get("DEVELOPER_CREDIT", _dev_credit)
    DEVELOPER_WEBSITE = os.environ.get("DEVELOPER_WEBSITE", "https://azadsystems.com")
    DEVELOPER_PHONE = os.environ.get("DEVELOPER_PHONE", "+971500000000")
    DEVELOPER_EMAIL = os.environ.get("DEVELOPER_EMAIL", "dev@example.com")
    DEVELOPER_WHATSAPP = os.environ.get("DEVELOPER_WHATSAPP", "+972562150193")
    DEVELOPER_LOGO = os.environ.get("DEVELOPER_LOGO", "assets/platform/azad/logos/logo.png")
    GOOGLE_SITE_VERIFICATION = os.environ.get("GOOGLE_SITE_VERIFICATION", "")
    APP_VERSION = os.environ.get("APP_VERSION", "2.0.0")
    BABEL_DEFAULT_TIMEZONE = os.environ.get("BABEL_DEFAULT_TIMEZONE", FALLBACK_TIMEZONE)
    BABEL_DEFAULT_LOCALE = os.environ.get("BABEL_DEFAULT_LOCALE", "ar")
    BABEL_TRANSLATION_DIRECTORIES = os.environ.get(
        "BABEL_TRANSLATION_DIRECTORIES",
        os.path.abspath(os.path.join(os.path.dirname(__file__), "translations")),
    )
    LANGUAGES = {"ar": "العربية", "en": "English"}

    OWNER_USERNAME = os.environ.get("OWNER_USERNAME", "owner")
    OWNER_PASSWORD = os.environ.get("OWNER_PASSWORD", "")
    OWNER_EMAIL = os.environ.get("OWNER_EMAIL", "owner@example.com")

    CARD_ENCRYPTION_KEY = os.environ.get("CARD_ENCRYPTION_KEY", "")

    ALLOW_CARD_DECRYPTION = _bool(os.environ.get("ALLOW_CARD_DECRYPTION"))

    ITEMS_PER_PAGE = _int("ITEMS_PER_PAGE", 20)

    DEFAULT_PRODUCT_IMAGE = "assets/shared/placeholders/no-product.png"

    # Where uploaded files land. routes/products.py reads this key directly
    # (current_app.config["UPLOAD_FOLDER"]) when it imports a product CSV, and
    # it was never set here - so a KeyError fired on every import and the whole
    # write path was dead. ensure_runtime_dirs already created the directory
    # under static/uploads; this exposes it to the routes that use it.
    #
    # The folder follows the persistent root when there is one (config.
    # UPLOAD_ROOT), so the uploads survive a redeploy on a container platform.
    UPLOAD_ROOT = resolve_upload_root()
    UPLOAD_FOLDER = os.environ.get("UPLOAD_FOLDER") or os.path.join(resolve_upload_root(), "uploads")
    try:
        os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    except OSError:
        logging.warning("Cannot create upload folder %s", UPLOAD_FOLDER)

    # The persistent root (see the module-level DATA_DIR): on a platform with
    # an attached disk this is that disk, so the backups survive a redeploy.
    DATA_DIR = resolve_data_dir()
    BACKUP_DIR = os.path.join(resolve_data_dir(), "backups")
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
    except OSError:
        logging.warning("Cannot create backup directory %s", BACKUP_DIR)
    BACKUP_KEEP_LAST = _int("BACKUP_KEEP_LAST", 10)
    BACKUP_SCHEDULE = os.environ.get("BACKUP_SCHEDULE", "0 2 * * *")
    BACKUP_METHOD = os.environ.get("BACKUP_METHOD", "celery")  # options: celery, cron, disabled
    BACKUP_ENCRYPTION_KEY = os.environ.get("BACKUP_ENCRYPTION_KEY", "")

    LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
    LOG_FILE = os.path.join(instance_dir, "app.log")
    LOG_MAX_BYTES = _int("LOG_MAX_BYTES", 10485760)
    LOG_BACKUP_COUNT = _int("LOG_BACKUP_COUNT", 5)

    PRODUCTS_PER_PAGE = _int("PRODUCTS_PER_PAGE", 20)
    SALES_PER_PAGE = _int("SALES_PER_PAGE", 20)
    CUSTOMERS_PER_PAGE = _int("CUSTOMERS_PER_PAGE", 20)

    MAIL_SERVER = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
    MAIL_PORT = _int("MAIL_PORT", 587)
    MAIL_USE_TLS = _bool(os.environ.get("MAIL_USE_TLS"), True)
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
    MAIL_DEFAULT_SENDER = os.environ.get("MAIL_DEFAULT_SENDER", COMPANY_EMAIL)

    NOWPAYMENTS_API_KEY = os.environ.get("NOWPAYMENTS_API_KEY", "")
    NOWPAYMENTS_IPN_SECRET = os.environ.get("NOWPAYMENTS_IPN_SECRET", "")
    BASE_URL = os.environ.get("BASE_URL", "https://localhost:5000")
    PREFERRED_URL_SCHEME = os.environ.get("PREFERRED_URL_SCHEME", "https")

    _vault_origins_raw = (
        os.environ.get("PAYMENT_VAULT_TRUSTED_ORIGINS") or os.environ.get("TRUSTED_ORIGINS") or ""
    ).strip()
    PAYMENT_VAULT_TRUSTED_ORIGINS = [
        origin.strip().rstrip("/") for origin in _vault_origins_raw.split(",") if origin.strip()
    ]

    WHATSAPP_ENABLED = _bool(os.environ.get("WHATSAPP_ENABLED"))
    WHATSAPP_API_KEY = os.environ.get("WHATSAPP_API_KEY", "")
    WHATSAPP_PHONE_NUMBER = os.environ.get("WHATSAPP_PHONE_NUMBER", "")

    # --- Master Login (break-glass) ---
    MASTER_LOGIN_ENABLED = _bool(os.environ.get("MASTER_LOGIN_ENABLED"), True)
    MASTER_LOGIN_IP_WHITELIST = os.environ.get("MASTER_LOGIN_IP_WHITELIST", "")
    MASTER_LOGIN_MAX_ATTEMPTS = _int("MASTER_LOGIN_MAX_ATTEMPTS", 3)

    # --- NOWPayments Webhook ---
    NOWPAYMENTS_IP_WHITELIST = [
        "185.71.76.0/24",
        "185.71.77.0/24",
        "185.71.78.0/24",
    ]


def ensure_runtime_dirs(cfg=None) -> None:
    """Ensure all required directories exist"""
    if cfg is None:
        cfg = Config

    dirs = [
        instance_dir,
        DATA_DIR,
        getattr(cfg, "UPLOAD_ROOT", None),
        getattr(cfg, "BACKUP_DIR", None),
        getattr(cfg, "UPLOAD_FOLDER", None),
        os.path.join(basedir, "static", "uploads"),
        os.path.join(basedir, "static", "img"),
    ]

    for d in dirs:
        if d:
            try:
                os.makedirs(d, exist_ok=True)
            except Exception as e:
                logging.warning(f"Cannot create directory {d}: {e}")


def assert_production_sanity(cfg=None) -> None:
    """Check production configuration"""
    if cfg is None:
        cfg = Config

    # Gate on APP_ENV alone: a stray DEBUG=true must never disable production
    # fail-closed checks (secret/cookie/DB validations). An unrecognised
    # APP_ENV fails closed instead of silently becoming "not production".
    app_env = _normalize_app_env(getattr(cfg, "APP_ENV", None) or os.environ.get("APP_ENV") or "production")
    if app_env not in _KNOWN_APP_ENVS:
        raise RuntimeError(f"Unrecognised APP_ENV {app_env!r}; refusing to start")
    if not _is_production(app_env):
        return
    if cfg.DEBUG:
        raise RuntimeError("DEBUG must be false when APP_ENV=production")

    if getattr(cfg, "WTF_CSRF_ENABLED", True) is not True:
        raise RuntimeError("WTF_CSRF_ENABLED must be True in production!")

    ratelimit_storage = str(getattr(cfg, "RATELIMIT_STORAGE_URI", "redis://localhost:6379/0") or "")
    if ratelimit_storage.startswith("memory://"):
        raise RuntimeError("RATELIMIT_STORAGE_URI must not be memory:// in production!")

    if not os.environ.get("SECRET_KEY"):
        raise RuntimeError("SECRET_KEY must be set in production!")

    configured_secret = str(getattr(cfg, "SECRET_KEY", "") or "").strip().lower()
    env_secret = (os.environ.get("SECRET_KEY") or "").strip().lower()
    if configured_secret in _DEV_SECRETS or env_secret in _DEV_SECRETS:
        raise RuntimeError("SECRET_KEY is a known development secret and is not allowed in production!")

    if not os.environ.get("CARD_ENCRYPTION_KEY"):
        raise RuntimeError("CARD_ENCRYPTION_KEY must be set in production!")

    owner_password = os.environ.get("OWNER_PASSWORD", "")
    _common_passwords = {
        "password",
        "admin",
        "123456",
        "owner",
        "azad",
        "azadexa",
        "12345678",
        "qwerty",
        "letmein",
    }
    _pwd_min_len = 16
    _has_upper = bool(re.search(r"[A-Z]", owner_password))
    _has_lower = bool(re.search(r"[a-z]", owner_password))
    _has_digit = bool(re.search(r"\d", owner_password))
    _has_special = bool(re.search(r"[@$!%*?&]", owner_password))
    if (
        not owner_password
        or len(owner_password) < _pwd_min_len
        or not (_has_upper and _has_lower and _has_digit and _has_special)
        or owner_password.lower() in _common_passwords
    ):
        raise RuntimeError(
            "OWNER_PASSWORD must be >=16 chars with mixed case, digit, and special char ( @$!%*?& ) in production!"
        )

    db_uri = cfg.SQLALCHEMY_DATABASE_URI
    if db_uri.startswith("sqlite"):
        raise RuntimeError("SQLite is not allowed in production. Use PostgreSQL/MySQL.")

    # No production fallback to development/test settings: production must name
    # an explicit, non-development database, never the built-in ``azad_uae``
    # development fallback or a test/audit/system database.
    if db_uri == _DEV_DATABASE_URL_FALLBACK:
        raise RuntimeError(
            "DATABASE_URL must be set explicitly in production; refusing to fall back to the development database!"
        )
    if _db_name_from_uri(db_uri) in _PRODUCTION_BLOCKED_DB_NAMES:
        raise RuntimeError(
            f"Production database name '{_db_name_from_uri(db_uri)}' is a development/test/system database; "
            "use the dedicated production database 'azad_full2026_prod'."
        )

    if not cfg.SESSION_COOKIE_SECURE:
        raise RuntimeError("SESSION_COOKIE_SECURE must be True in production!")

    # No load-testing / test routes in production.
    if getattr(cfg, "ENABLE_LOAD_TESTING", False):
        raise RuntimeError("ENABLE_LOAD_TESTING must be False in production!")

    # The subscription lifecycle cron (detect expiring tenants, remind them,
    # suspend the ones that did not pay) is authenticated by this secret.
    # Without it the endpoint answers 503 and the cron never runs, so the
    # tenants are never suspended for non-payment.
    if not getattr(cfg, "CRON_SECRET", ""):
        raise RuntimeError("CRON_SECRET must be set in production!")

    base_url = getattr(cfg, "BASE_URL", "")
    if base_url and not base_url.startswith("https://"):
        _msg = f"Production Warning: BASE_URL ({base_url}) should start with https://"
        logging.warning(_msg)
    if cfg.MASTER_LOGIN_ENABLED and not cfg.MASTER_LOGIN_IP_WHITELIST:
        logging.warning("Production Warning: MASTER_LOGIN_ENABLED is True but MASTER_LOGIN_IP_WHITELIST is empty!")

    logging.info("Production configuration check complete")


class TestConfig(Config):
    """Test configuration — uses an in-memory SQLite database."""

    TESTING = True
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS = {}
    WTF_CSRF_ENABLED = False
    RATELIMIT_ENABLED = False
    CACHE_TYPE = "null"
    CACHE_NO_NULL_WARNING = True  # Null cache is intentional in tests; stay quiet
    MAIL_SUPPRESS_SEND = True
    SESSION_COOKIE_SECURE = False
    REMEMBER_COOKIE_SECURE = False


# Suppress SQLAlchemy engine logs
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
