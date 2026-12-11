"""Seed test user accounts for multi-role Playwright / Schemathesis auth.

Usage:
    python scripts/ops/auth/setup_test_users.py

Creates one user per role (super_admin, tenant_owner, store_manager, cashier)
in an isolated test tenant. Exports storage-state JSON files to scripts/ops/auth/
for Playwright context injection.
"""

import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

# scripts/ops/auth/ -> repository root is three levels up (the script used
# to live in scripts/auth/, where two were enough).
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../.."))

STORAGE_DIR = os.path.join(os.path.dirname(__file__))
BASE_URL = os.environ.get("TEST_BASE_URL", "http://localhost:5000")
ADMIN_EMAIL = "test-super@azad.test"
ADMIN_PASSWORD = "TestSuper@123456"


def _setup():
    # Seeding runs downstream of a migrated schema, so startup maintenance that
    # queries tables does not need to be disabled any more.
    os.environ.pop("SKIP_SYSTEM_INTEGRITY", None)

    from app.factory import create_app
    from config import TestConfig
    from extensions import db

    # Honor an explicitly provided DATABASE_URL (e.g. the CI e2e-tours job's
    # postgres service): seeding then lands in the SAME database the gunicorn
    # app serves. Without it we fall back to TestConfig's throwaway in-memory
    # SQLite.
    db_uri = (os.environ.get("DATABASE_URL") or "").strip()
    if db_uri:
        TestConfig = type(
            "SeededTestConfig",
            (TestConfig,),
            {"SQLALCHEMY_DATABASE_URI": db_uri, "SQLALCHEMY_ENGINE_OPTIONS": {}},
        )

    app = create_app(config_class=TestConfig)

    # The schema comes from Alembic, like every other schema in this system.
    #
    # This used to be db.create_all(), which made this script a third source of
    # truth for the schema: a definition built from model metadata, running
    # alongside migrations. They drift as soon as a migration is
    # hand-corrected or an index is added in one of the two, and create_all
    # cannot alter an existing table - so a database that was merely behind
    # would silently stay behind. app/bootstrap.py owns the schema step; here we
    # just ask Flask-Migrate to bring the database up to head before seeding into
    # it.
    with app.app_context():
        from flask_migrate import upgrade

        upgrade()
        # If the chain produced no tables at all, say so plainly rather than
        # letting a confusing "relation does not exist" surface later.
        from sqlalchemy import inspect

        tables = set(inspect(db.engine).get_table_names())
        if "users" not in tables:
            raise RuntimeError(
                "Alembic upgrade completed but 'users' is still missing; refusing to seed into an unmigrated database."
            )
    return app, db


def _seed(db):
    from models import Branch, Role, Tenant, User, Warehouse

    uid = uuid.uuid4().hex[:8]

    tenant = Tenant(
        name=f"AuthTest {uid}",
        name_ar=f"اختبار الصلاحية {uid}",
        slug=f"authtest-{uid}",
        default_currency="ILS",
        base_currency="ILS",
        enable_tax=True,
        default_tax_rate=Decimal("16.00"),
        enable_pos=True,
        is_active=True,
        is_suspended=False,
        subscription_plan="pro",
        subscription_plan_duration="monthly",
        subscription_end=datetime.now(UTC) + timedelta(days=30),
        max_users=50,
        max_branches=5,
    )
    db.session.add(tenant)
    db.session.flush()

    branch = Branch(
        tenant_id=tenant.id,
        name=f"Main {uid}",
        code=f"BR{uid[:4].upper()}",
        is_active=True,
    )
    db.session.add(branch)
    db.session.flush()

    warehouse = Warehouse(
        tenant_id=tenant.id,
        name=f"Main WH {uid}",
        is_active=True,
    )
    db.session.add(warehouse)
    db.session.flush()

    role_map = {}
    for slug, label in [
        ("super_admin", "Super Admin"),
        ("tenant_owner", "Tenant Owner"),
        ("store_manager", "Store Manager"),
        ("cashier", "Cashier"),
    ]:
        role = Role.query.filter_by(slug=slug).first()
        created = role is None
        if created:
            role = Role(
                name=label,
                name_ar=label,
                slug=slug,
                description=f"Automated test role: {slug}",
            )
            db.session.add(role)
            db.session.flush()
            # A role with no permission rows answers 403 on every gated route,
            # which makes browser tours test the fixture instead of the app.
            # Only seed permissions for roles this script creates; seeded
            # production roles keep their own, already-tested permission sets.
            from models import Permission

            if slug in ("super_admin", "tenant_owner"):
                role.permissions = Permission.query.all()
            elif slug == "store_manager":
                wanted = {
                    "manage_sales",
                    "manage_purchases",
                    "manage_products",
                    "manage_customers",
                    "manage_suppliers",
                    "manage_warehouse",
                    "manage_expenses",
                    "view_reports",
                    "view_ledger",
                    "manage_payments",
                    "manage_store",
                    "override_sale_price",
                    "pos_void_line",
                    "pos_discount_override",
                    "pos_no_sale_drawer",
                    "pos_pay_in_out",
                    "pos_authorize_override",
                    "pos_view_expected",
                    "pos_return",
                    "view_kds",
                }
                role.permissions = Permission.query.filter(Permission.code.in_(wanted)).all()
            elif slug == "cashier":
                wanted = {
                    "manage_sales",
                    "view_customers",
                    "view_products",
                    "override_sale_price",
                    "pos_void_line",
                    "pos_discount_override",
                    "pos_no_sale_drawer",
                    "pos_pay_in_out",
                    "pos_authorize_override",
                    "pos_view_expected",
                    "pos_return",
                    "view_kds",
                }
                role.permissions = Permission.query.filter(Permission.code.in_(wanted)).all()
            db.session.flush()
        role_map[slug] = role

    users = []
    for slug, email_slug in [
        ("super_admin", "super"),
        ("tenant_owner", "owner"),
        ("store_manager", "manager"),
        ("cashier", "cashier"),
    ]:
        email = f"test-{email_slug}-{uid}@azad.test"
        password = f"Test{slug.title().replace('_', '')}@123!"
        user = User(
            tenant_id=tenant.id,
            email=email,
            username=f"{email_slug}-{uid}",
            full_name=slug.replace("_", " ").title(),
            role_id=role_map[slug].id,
            branch_id=branch.id,
            is_active=True,
            email_verified=True,
        )
        user.set_password(password)
        db.session.add(user)
        db.session.flush()
        users.append(
            {"slug": slug, "email": email, "username": f"{email_slug}-{uid}", "password": password, "user_id": user.id}
        )

    db.session.commit()
    return tenant, branch, warehouse, users


def _export_state(app, users, tenant):
    """Export storage-state JSON for each user role."""
    from flask import session as flask_session
    from flask_login import login_user

    state_dir = os.path.join(STORAGE_DIR)
    os.makedirs(state_dir, exist_ok=True)

    # Write credentials file for JS tours to perform real form login (deterministic per run)
    creds_path = os.path.join(state_dir, "test_users.json")
    with open(creds_path, "w", encoding="utf-8") as cf:
        json.dump(
            {u["slug"]: {"email": u["email"], "username": u["username"], "password": u["password"]} for u in users},
            cf,
            ensure_ascii=False,
            indent=2,
        )
    print(f"  [OK] Exported {creds_path}")

    with app.app_context():
        for u in users:
            from models import User as UserModel

            user = UserModel.query.get(u["user_id"])
            with app.test_request_context():
                login_user(user)
                flask_session["tenant_id"] = tenant.id
                flask_session["role"] = u["slug"]
                flask_session["language"] = "ar"
                # Valid Playwright storageState (cookies must be an array, origins required)
                # Keep custom app data under `_app` so Python tours can still inspect it if needed,
                # but the top-level shape must be Playwright-valid for both Python and JS runners.
                state = {
                    "cookies": [],
                    "origins": [],
                    "_app": {
                        "session": dict(flask_session),
                        "user": {
                            "id": user.id,
                            "email": user.email,
                            "tenant_id": tenant.id,
                            "role_slug": u["slug"],
                        },
                        "meta": {
                            "base_url": BASE_URL,
                            "tenant_slug": tenant.slug,
                        },
                    },
                }
                path = os.path.join(state_dir, f"{u['slug']}_state.json")
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(state, f, ensure_ascii=False, indent=2, default=str)
                print(f"  [OK] Exported {path}")


def main():
    print("=== Auth Test Users Setup ===\n")
    app, db = _setup()
    with app.app_context():
        tenant, branch, warehouse, users = _seed(db)
        print(f"  Tenant: {tenant.slug} (id={tenant.id})")
        for u in users:
            print(f"  User: {u['slug']:20s} email={u['email']}")
        _export_state(app, users, tenant)
    print("\nDone. Playwright projects load these states via scripts/playwright.config.json.")


if __name__ == "__main__":
    main()
