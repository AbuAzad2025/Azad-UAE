#!/usr/bin/env python3
"""
First-run for PRODUCTION — clean, idempotent, no mess, no demo data.

Runs the canonical Alembic migrations and seeds only ESSENTIAL data
(permissions, roles, owner, currencies, industry fields, base GL chart).
It does NOT create demo companies/customers/suppliers/partners/products/
stock/invoices/receipts/payments/cheques/opening balances/financial rows and
does NOT copy old business data.

Usage:
    export SECRET_KEY="..."                # required, 32+ chars
    # Runtime role (DML only; never owns the DB/schema):
    export DATABASE_URL="postgresql+psycopg2://azad_app:...@host:5432/azad_full2026_prod"
    # Migration role/connection, used ONLY by this authorized migration run
    # (migrations/env.py); never by the web runtime or tests:
    export MIGRATION_DATABASE_URL="postgresql+psycopg2://azad_migrate:...@host:5432/azad_full2026_prod"
    # Production requires a shared rate-limit store (no memory:// fallback):
    export RATELIMIT_STORAGE_URI="redis://..."
    export OWNER_PASSWORD="Strong@123..."  # required in production
    export OWNER_USERNAME="owner"          # optional, default owner
    export OWNER_EMAIL="owner@company.com" # optional
    python scripts/ops/first_run_prod.py

Database creation is a SEPARATE explicit provisioning operation, never part
of startup. Pass --create-database to this one-off script only when authorized,
with DATABASE_ADMIN_URL set to the restricted admin role (azad_admin):

    export DATABASE_ADMIN_URL="postgresql+psycopg2://azad_admin:...@host:5432/postgres"
    python scripts/ops/first_run_prod.py --create-database

Idempotent: safe to re-run. Will not delete existing tenant data.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _run(cmd: list[str], env: dict | None = None) -> None:
    print(f"$ {' '.join(cmd)}")
    subprocess.run(cmd, check=True, cwd=str(PROJECT_ROOT), env=env)  # nosec B603


def _ensure_db(db_url: str) -> None:
    """Explicit provisioning only: create the DB with the admin role.

    Never derives admin credentials from the runtime URL. Requires
    DATABASE_ADMIN_URL (azad_admin) and is only called with --create-database.
    """
    if db_url.startswith("sqlite"):
        return
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import NullPool

    admin_url = (os.environ.get("DATABASE_ADMIN_URL") or "").strip()
    if not admin_url:
        raise SystemExit("DATABASE_ADMIN_URL (azad_admin) is required to create the production database")
    dbname = make_url(db_url).database or ""
    if not dbname:
        raise SystemExit("DATABASE_URL has no database name")
    eng = create_engine(
        admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool, connect_args={"connect_timeout": 5}
    )
    with eng.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname=:n"), {"n": dbname}).scalar()
        if not exists:
            quoted = '"' + dbname.replace('"', '""') + '"'
            conn.execute(text(f"CREATE DATABASE {quoted} WITH ENCODING 'UTF8' TEMPLATE template0"))
            print(f"created database {dbname}")
        else:
            print(f"database {dbname} already exists - keeping data")
    eng.dispose()


def _which(cmd: str) -> str | None:
    """Resolve a binary on PATH; returns absolute path or None."""
    from shutil import which

    return which(cmd)


def _ensure_assets_build(env: dict) -> None:
    """Best-effort asset build for dist_url() cache-busted minified files.

    Safe to call in all environments:
    * If node+npm are missing AND dist/ is already populated → skip silently
      (dist_url falls back to originals, app still works).
    * If node+npm are missing AND dist/ is empty/missing → print a one-line
      warning so operators know the unminified originals are being served.
    * Otherwise: install deps (npm ci if package-lock exists) + run build:assets.
    """
    css_dist = PROJECT_ROOT / "static" / "css" / "dist"
    js_dist = PROJECT_ROOT / "static" / "js" / "dist"
    pkg_json = PROJECT_ROOT / "package.json"
    pkg_lock = PROJECT_ROOT / "package-lock.json"

    if not pkg_json.is_file():
        return

    dist_populated = (
        css_dist.is_dir() and any(css_dist.glob("*.css")) and js_dist.is_dir() and any(js_dist.rglob("*.js"))
    )

    npm_cmd = _which("npm")
    node_cmd = _which("node")
    can_build = bool(npm_cmd and node_cmd)

    if not can_build:
        if dist_populated:
            print("assets: dist/ already populated; skipping npm build (node/npm not on PATH)")
        else:
            print(
                "WARN: assets: dist/ is empty and node/npm were not found on PATH. "
                "The app still works via unminified originals (dist_url fallback). "
                "Install Node.js 22+ and re-run, or run manually:",
                file=sys.stderr,
            )
            print("      npm ci  &&  npm run build:assets\n", file=sys.stderr)
        return

    node_modules_dir = PROJECT_ROOT / "node_modules"
    if not node_modules_dir.is_dir() or not (node_modules_dir / ".package-lock.json").is_file():
        lock_exists = pkg_lock.is_file()
        assert npm_cmd is not None
        install_args = [npm_cmd, "ci" if lock_exists else "install", "--no-audit", "--no-fund"]
        print(f"assets: installing node deps ({'npm ci' if lock_exists else 'npm install'})…")
        try:
            _run(install_args, env=env)
        except Exception as exc:  # pragma: no cover - operator feedback
            print(f"WARN: npm install failed ({exc}); continuing with unminified assets", file=sys.stderr)
            return

    print("assets: running npm run build:assets …")
    try:
        assert npm_cmd is not None
        _run([npm_cmd, "run", "build:assets"], env=env)
    except Exception as exc:  # pragma: no cover - operator feedback
        print(f"WARN: build:assets failed ({exc}); continuing with unminified assets", file=sys.stderr)


def main() -> None:
    env = os.environ.copy()
    # Production sanity — these must be set, otherwise factory will abort
    for var in ("SECRET_KEY", "DATABASE_URL", "OWNER_PASSWORD"):
        if not env.get(var):
            print(f"ERROR: {var} must be set in production", file=sys.stderr)
            sys.exit(1)
    # Migration must run with its own authorized connection, never the
    # runtime role: the runtime role cannot modify the schema.
    if not (env.get("MIGRATION_DATABASE_URL") or "").strip():
        print(
            "ERROR: MIGRATION_DATABASE_URL (azad_migrate) must be set for this authorized "
            "migration operation; refusing to migrate with the runtime DATABASE_URL",
            file=sys.stderr,
        )
        sys.exit(1)

    env.setdefault("APP_ENV", "production")
    env.setdefault("FLASK_ENV", "production")
    env.setdefault("OWNER_USERNAME", "owner")
    env.setdefault("OWNER_EMAIL", "owner@system.local")
    # Production safety: NEVER fall back to memory:// for required services.
    # CACHE_TYPE / RATELIMIT_STORAGE_URI / CELERY_* must be provided explicitly
    # (e.g. redis). assert_production_sanity refuses memory:// in production.

    # 0. Build minified CSS/JS dist/ (best-effort; safe no-op fallback if missing)
    _ensure_assets_build(env)

    # 1. Database creation is an explicit provisioning step, never startup.
    if "--create-database" in sys.argv[1:]:
        _ensure_db(env["DATABASE_URL"])
    else:
        print("database creation skipped (explicit provisioning only: pass --create-database)")

    # 2. Run migrations through the separate migration role.
    _run([sys.executable, "-m", "flask", "db", "upgrade"], env=env)

    # 3. Trigger system_init (56 permissions, 17 roles, owner from
    # OWNER_PASSWORD, 3 currencies, 74 industry fields, 118 base GL accounts)
    _run([sys.executable, "-c", "from app import create_app; app=create_app(); print('system_init done')"], env=env)

    # 4. Only ESSENTIAL data is seeded by system_init (56 permissions, 17 roles,
    # owner from OWNER_PASSWORD, 3 currencies, 74 industry fields, 118 base GL
    # accounts + system settings). No SaaS packages (platform owner creates
    # those in Owner panel), no demo tenants/companies, no financial rows.
    # (No automatic demo seeding; no uncontrolled automatic migrations.)

    # 5. Verify
    _run([sys.executable, "-m", "flask", "db", "current"], env=env)
    print("\n[OK] Prod first-run complete - DB ready at", env["DATABASE_URL"].split("@")[-1])
    print(f"   Owner: {env['OWNER_USERNAME']} / {env['OWNER_EMAIL']}")
    print("   No demo data created. Create tenants via Owner panel: /owner/tenants/create")
    css_dist = PROJECT_ROOT / "static" / "css" / "dist" / "landing.css"
    if css_dist.is_file():
        size_kb = round(css_dist.stat().st_size / 1024, 1)
        print(f"   Assets: dist/ built OK (landing.css minified ~{size_kb} KB + SHA-256 cache bust)")
    else:
        print("   Assets: serving originals (dist/ not built; install Node.js to enable minified bundles)")
    print("   Run: gunicorn -w 4 -b 0.0.0.0:8000 wsgi:app")


if __name__ == "__main__":
    main()
