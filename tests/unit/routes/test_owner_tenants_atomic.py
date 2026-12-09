"""Wave 3F — ``tenant_create`` commits the whole onboarding exactly once.

Before this change the handler opened three separate boundaries (tenant, GL
setup, activation) and the default users were only flushed. Without a package
the users were therefore discarded at teardown while the tenant survived.
These tests pin the single boundary, the users in both package scenarios, the
rollback of every staged row on failure and the post-commit audit ordering.
"""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from utils.db_safety import atomic_transaction as real_atomic_transaction


@pytest.fixture
def to_client(app_factory, bypass_owner_auth):
    from routes.owner import owner_bp

    app = app_factory(owner_bp)
    return app.test_client()


@pytest.fixture
def db_client(app, bypass_owner_auth):
    """A client against the migrated, isolated PostgreSQL test database.

    Other owner route modules patch ``routes.owner.tenants.Tenant`` and its
    audit helpers with MagicMocks. Their patches are normally restored, but
    the shared autouse cleanup rebinds ``db`` first and can leave stale mocks
    in the route module's other names. A mock passed to ``Session.add`` is
    treated by SQLAlchemy as an already-deleted instance, so a DB-backed
    onboarding test then fails with "Instance ... has been deleted". Rebind
    those module-level names from their canonical sources before the request.
    """
    import routes.owner.tenants as tenants_module
    from extensions import db as real_db
    from models import Tenant as real_tenant
    from routes.owner.shared import _audit_owner_db_action, _invalidate_owner_changes

    tenants_module.Tenant = real_tenant
    tenants_module.db = real_db
    tenants_module._audit_owner_db_action = _audit_owner_db_action
    tenants_module._invalidate_owner_changes = _invalidate_owner_changes
    return app.test_client()


def _tenant_mock(slug="w3f", *, tid=77, enable_maintenance=False):
    tenant = MagicMock()
    tenant.id = tid
    tenant.name = "W3F Co"
    tenant.name_ar = "شركة وثلاثة ف"
    tenant.name_en = "W3F Co"
    tenant.slug = slug
    tenant.enable_maintenance = enable_maintenance
    return tenant


def _form(slug, **extra):
    data = {"name_ar": "شركة اختبار", "slug": slug, "default_currency": "AED"}
    data.update(extra)
    return data


def _post_create(client, data, **kwargs):
    """POST the create form with every provisioning step isolated behind a spy."""
    tenant = kwargs.pop("tenant", None) or _tenant_mock(data.get("slug", "w3f"))
    session = kwargs.pop("session", None) or MagicMock()
    user_cls = MagicMock()
    user_cls.query.filter_by.return_value.first.return_value = None
    role_cls = MagicMock()
    role_cls.query.filter_by.return_value.first.return_value = MagicMock(id=5)
    activate = MagicMock(side_effect=kwargs.pop("activate_side_effect", None))
    audit = kwargs.pop("audit", None) or MagicMock()
    owner_audit = kwargs.pop("owner_audit", None) or MagicMock()
    flash_spy = MagicMock()

    with ExitStack() as stack:
        stack.enter_context(patch("services.owner_ops_service.OwnerOpsService.active_packages_sorted", return_value=[]))
        stack.enter_context(patch("services.owner_ops_service.OwnerOpsService.find_tenant_by_slug", return_value=None))
        stack.enter_context(patch("routes.owner.tenants.Tenant", return_value=tenant))
        stack.enter_context(patch("routes.owner.tenants.db.session", session))
        boundary = stack.enter_context(patch("routes.owner.tenants.atomic_transaction", wraps=real_atomic_transaction))
        stack.enter_context(patch("models.ensure_default_pos_order_types"))
        stack.enter_context(patch("services.gl_service.GLService.ensure_core_accounts"))
        stack.enter_context(
            patch(
                "services.gl_service.GLService.ensure_gl_mappings",
                side_effect=kwargs.pop("gl_mappings_side_effect", None),
            )
        )
        stack.enter_context(
            patch(
                "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
                activate,
            )
        )
        stack.enter_context(patch("models.Role", role_cls))
        stack.enter_context(patch("models.User", user_cls))
        stack.enter_context(patch("routes.owner.tenants._invalidate_owner_changes"))
        stack.enter_context(patch("routes.owner.tenants._audit_owner_db_action", owner_audit))
        stack.enter_context(patch("routes.owner.tenants.LoggingCore.log_audit", audit))
        stack.enter_context(patch("routes.owner.tenants.flash", flash_spy))
        stack.enter_context(patch("routes.owner.tenants.render_template", return_value="form"))
        response = client.post("/owner/tenants/create", data=data)

    return {
        "response": response,
        "boundary": boundary,
        "session": session,
        "user_cls": user_cls,
        "role_cls": role_cls,
        "activate": activate,
        "audit": audit,
        "owner_audit": owner_audit,
        "flash": flash_spy,
    }


class TestSingleBoundary:
    def test_tenant_create_uses_one_commit_boundary(self, to_client):
        data = _form("w3f-single", admin_password="pw", enable_pos="on", enable_gl="on")
        m = _post_create(to_client, data)

        assert m["response"].status_code == 302
        assert m["boundary"].call_count == 1
        assert m["boundary"].call_args.args == ("tenant_create",)
        assert m["session"].commit.call_count == 1
        assert m["session"].rollback.call_count == 0

    def test_default_users_are_written_inside_the_boundary_without_package(self, to_client):
        data = _form("w3f-nopkg", admin_password="pw", enable_pos="on", enable_gl="on")
        m = _post_create(to_client, data)

        assert m["response"].status_code == 302
        assert m["user_cls"].call_count == 3
        assert [c.kwargs["username"] for c in m["user_cls"].call_args_list] == [
            "w3f-nopkg-admin",
            "w3f-nopkg-cashier",
            "w3f-nopkg-accountant",
        ]
        # The tenant, one intentional main branch, and the three users are all
        # flushed before the single commit. (This assertion previously hardcoded
        # 4, before automatic main-branch initialization added the Branch.) The
        # correct invariant is not the bare object count but that a single
        # intentional main branch is created inside the same boundary.
        from models import Branch

        added = [c.args[0] for c in m["session"].add.call_args_list]
        branches = [o for o in added if isinstance(o, Branch)]
        users_added = [o for o in added if o is m["user_cls"].return_value]
        assert len(branches) == 1
        assert branches[0].is_main is True
        assert branches[0].code == "MAIN"
        assert len(users_added) == 3
        # tenant + one main branch + three users, nothing more
        assert m["session"].add.call_count == len(branches) + len(users_added) + 1
        assert m["session"].commit.call_count == 1
        assert m["session"].rollback.call_count == 0

    def test_default_users_are_written_inside_the_boundary_with_package(self, to_client):
        data = _form(
            "w3f-pkg",
            admin_password="pw",
            package_id="7",
            subscription_plan_duration="annual",
        )
        m = _post_create(to_client, data)

        assert m["response"].status_code == 302
        assert m["activate"].call_args.kwargs["commit"] is False
        assert m["user_cls"].call_count >= 1
        assert f"{data['slug']}-admin" in [c.kwargs["username"] for c in m["user_cls"].call_args_list]
        assert m["session"].commit.call_count == 1

    def test_failure_rolls_back_and_does_not_emit_audit(self, to_client):
        data = _form("w3f-fail", admin_password="pw")
        m = _post_create(
            to_client,
            data,
            gl_mappings_side_effect=RuntimeError("provisioning exploded"),
        )

        assert m["response"].status_code == 200
        assert m["boundary"].call_count == 1
        assert m["session"].rollback.call_count == 1
        assert m["session"].commit.call_count == 0
        m["owner_audit"].assert_not_called()
        m["audit"].assert_not_called()
        assert any("خطأ في إنشاء التينانت" in str(c) for c in m["flash"].call_args_list)

    def test_audit_is_emitted_after_the_commit(self, to_client):
        order: list[str] = []
        session = MagicMock()
        session.commit.side_effect = lambda: order.append("commit")
        owner_audit = MagicMock(side_effect=lambda *a, **k: order.append("owner_audit"))
        audit = MagicMock(side_effect=lambda *a, **k: order.append("audit"))

        m = _post_create(
            to_client,
            _form("w3f-order", admin_password="pw"),
            session=session,
            owner_audit=owner_audit,
            audit=audit,
        )

        assert m["response"].status_code == 302
        assert order == ["commit", "owner_audit", "audit"]


@pytest.fixture
def seeded_default_roles(app):
    """The test app skips system seeding; create the three roles onboarding needs."""
    from extensions import db
    from models import Role

    slugs = ("super_admin", "cashier", "accountant")
    created = []
    for slug in slugs:
        if Role.query.filter_by(slug=slug).first() is None:
            role = Role(name=slug, name_ar=slug, slug=slug, is_active=True)
            db.session.add(role)
            created.append(role)
    if created:
        db.session.commit()
    yield
    for role in created:
        db.session.delete(role)
    if created:
        db.session.commit()


def _cleanup_tenant(tenant_id):
    """Remove every row the create handler provisioned for one tenant."""
    from sqlalchemy import text

    from extensions import db

    for table in ("gl_account_mappings", "gl_accounts", "pos_order_types", "users"):
        db.session.execute(text(f"DELETE FROM {table} WHERE tenant_id = :tid"), {"tid": tenant_id})
    db.session.execute(text("DELETE FROM tenants WHERE id = :tid"), {"tid": tenant_id})
    db.session.commit()


class TestRealDatabaseBoundary:
    def test_default_users_are_persisted_with_a_package(self, db_client, seeded_default_roles):
        from decimal import Decimal

        from extensions import db
        from models import Tenant, User
        from models.package import Package

        package = Package(
            name_ar="باقة اختبار",
            name_en="W3F Package",
            slug=f"w3f-pkg-{uuid4().hex[:8]}",
            price=Decimal("1.000"),
            is_active=True,
            enable_pos=True,
            enable_gl=True,
            enable_maintenance=False,
        )
        db.session.add(package)
        db.session.commit()
        package_id = package.id

        slug = f"w3f-real-{uuid4().hex[:8]}"
        tenant_id = None
        try:
            response = db_client.post(
                "/owner/tenants/create",
                data=_form(
                    slug,
                    admin_password="TestPass123!",
                    package_id=str(package_id),
                    subscription_plan_duration="monthly",
                ),
            )
            assert response.status_code == 302

            tenant = Tenant.query.filter_by(slug=slug).first()
            assert tenant is not None
            tenant_id = tenant.id

            users = User.query.filter_by(tenant_id=tenant_id).all()
            usernames = {u.username for u in users}
            assert f"{slug}-admin" in usernames
            assert f"{slug}-cashier" in usernames
            assert f"{slug}-accountant" in usernames
            assert all(u.check_password("TestPass123!") for u in users)
        finally:
            if tenant_id is not None:
                _cleanup_tenant(tenant_id)
            db.session.delete(package)
            db.session.commit()

    def test_failure_after_users_rolls_back_tenant_chart_and_users(self, db_client, seeded_default_roles):
        from decimal import Decimal

        from models import Tenant, User
        from models.gl import GLAccount
        from models.package import Package
        from models.pos_order_type import PosOrderType
        from services.saas_provisioning_service import SaaSProvisioningService

        slug = f"w3f-rb-{uuid4().hex[:8]}"
        package_slug = f"w3f-pkg-{uuid4().hex[:8]}"
        package = Package(
            name_ar="باقة اختبار",
            name_en="W3F Package",
            slug=package_slug,
            price=Decimal("1.000"),
            is_active=True,
        )
        from extensions import db

        db.session.add(package)
        db.session.commit()
        package_id = package.id

        gl_before = GLAccount.query.count()
        pos_before = PosOrderType.query.count()
        try:
            with patch.object(
                SaaSProvisioningService,
                "activate_purchased_package",
                side_effect=RuntimeError("activation exploded"),
            ):
                response = db_client.post(
                    "/owner/tenants/create",
                    data=_form(
                        slug,
                        admin_password="TestPass123!",
                        package_id=str(package_id),
                        subscription_plan_duration="annual",
                    ),
                )
            assert response.status_code == 200

            # The failure happens after the tenant, chart and default users
            # were flushed — the boundary must undo all three.
            assert Tenant.query.filter_by(slug=slug).first() is None
            assert User.query.filter(User.username.like(f"{slug}-%")).count() == 0
            assert GLAccount.query.count() == gl_before
            assert PosOrderType.query.count() == pos_before
        finally:
            db.session.delete(package)
            db.session.commit()
