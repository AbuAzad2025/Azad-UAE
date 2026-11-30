"""Batch 1 security-isolation hardening — behaviour-level tests (W1E).

These tests exercise the *real* production code paths introduced by the Batch 1
fixes: one canonical ``TenantIsolationError`` mapped to a deterministic 403, a
fail-closed tenant ownership guard that audits cross-tenant probes, cache keys
salted by tenant/branch/arguments, profile password changes through
``User.set_password``, the shared anti-escalation helper for tenant users, and
the payroll employee-scope guard.

External boundaries (the cache backend, the error log sink, the clock) are
mocked; the behaviour under test is not.
"""

from __future__ import annotations

import re
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g
from werkzeug.exceptions import Forbidden, NotFound
from werkzeug.security import check_password_hash

from utils.exceptions import TenantIsolationError

_NEW_PASSWORD = "Zx9!qw8#VmLp"


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _actor(*, tenant_id=None, branch_id=None, is_owner=False, actor_id=91):
    """An authenticated actor whose resolve helpers work without a request.

    ``_get_current_object`` is what ``utils.tenanting._resolve_user`` calls on
    the Flask-Login proxy; returning the object itself makes the real resolver
    see this actor instead of a fresh auto-attribute mock.
    """
    user = MagicMock()
    user.is_authenticated = True
    user.is_active = True
    user.is_owner = is_owner
    user.tenant_id = tenant_id
    user.branch_id = branch_id
    user.id = actor_id
    user.role = None
    user._get_current_object.return_value = user
    return user


class TestCanonicalTenantIsolationError:
    def test_every_issuer_raises_the_one_canonical_class(self):
        from utils import exceptions, tenant_orm

        canonical = exceptions.TenantIsolationError
        assert tenant_orm.TenantIsolationError is canonical
        # A plain Exception, not an HTTPException: tenant routes re-raise
        # HTTPExceptions from their broad handlers, so the 403 must be mapped
        # by app.handlers by name instead of by inheritance.
        assert canonical.__mro__[1] is Exception
        assert canonical.code == 403
        assert canonical.description == "Tenant isolation violation"

        with pytest.raises(canonical, match="tenant 9 vs 1"):
            raise tenant_orm.TenantIsolationError("tenant 9 vs 1")

    def test_app_exception_handler_maps_it_to_a_deterministic_403(self):
        from app.handlers import register_error_handlers

        probe = Flask(__name__)
        probe.config.update(TESTING=True, SECRET_KEY="w1e-probe-secret")

        @probe.route("/api/w1e-probe")
        def _raise_tenant_error():
            raise TenantIsolationError("tenant 9 vs 1")

        register_error_handlers(probe)
        with patch("app.handlers.LoggingCore.log_error") as log_error:
            response = probe.test_client().get("/api/w1e-probe")

        assert response.status_code == 403
        assert response.get_json() == {"success": False, "error": "Forbidden"}
        log_error.assert_called_once()
        assert log_error.call_args.kwargs["category"] == "SECURITY"
        assert log_error.call_args.kwargs["source"] == "app.errorhandler.tenant_isolation"


class TestTenantOwnershipGuard:
    @pytest.fixture
    def request_ctx(self, app):
        with app.test_request_context("/"):
            yield

    def test_same_tenant_access_succeeds(self, request_ctx, sample_tenant, sample_product):
        from models import Product
        from utils.tenant_security import validate_tenant_ownership

        g.active_tenant_id = sample_tenant.id
        actor = _actor(tenant_id=sample_tenant.id)

        @validate_tenant_ownership(Product)
        def view(product_id):
            return f"ok:{product_id}"

        with patch("utils.tenant_security.current_user", actor), patch("utils.logger.log_security") as sec_log:
            assert view(product_id=sample_product.id) == f"ok:{sample_product.id}"
        sec_log.assert_not_called()

    def test_cross_tenant_attempt_is_refused_and_audited(self, request_ctx, db_session, sample_tenant):
        from decimal import Decimal

        from models import Product, Tenant
        from utils.tenant_security import validate_tenant_ownership

        other = Tenant(
            name=f"Other W1E {uuid.uuid4().hex[:6]}",
            name_ar="أخرى",
            slug=_unique("other-w1e"),
            email=f"{_unique('other-w1e')}@example.com",
            country="AE",
            subscription_plan="basic",
        )
        db_session.add(other)
        db_session.commit()
        foreign_product = Product(
            tenant_id=other.id,
            name="Foreign W1E Product",
            sku=_unique("SKU-FOREIGN"),
            cost_price=Decimal("10.000"),
            regular_price=Decimal("20.000"),
            current_stock=Decimal("1.000"),
        )
        db_session.add(foreign_product)
        db_session.commit()

        g.active_tenant_id = sample_tenant.id
        actor = _actor(tenant_id=sample_tenant.id)

        @validate_tenant_ownership(Product)
        def view(product_id):
            return "should-not-be-reached"

        with (
            patch("utils.tenant_security.current_user", actor),
            patch("utils.logger.log_security") as sec_log,
            pytest.raises((NotFound, TenantIsolationError)),
        ):
            view(product_id=foreign_product.id)

        # Refusal is opaque to the caller but auditable server-side, with the
        # actor, requested tenant and active tenant all recorded.
        sec_log.assert_called_once()
        kwargs = sec_log.call_args.kwargs
        assert kwargs["event"] == "cross_tenant_attempt"
        assert kwargs["requested_tenant_id"] == int(other.id)
        assert kwargs["active_tenant_id"] == int(sample_tenant.id)
        assert kwargs["user_id"] == actor.id
        assert kwargs["model"] == "Product"

    def test_stale_g_active_tenant_is_not_trusted(self, request_ctx, sample_tenant, sample_product):
        from models import Product
        from utils.tenant_security import validate_tenant_ownership

        # The stale stamp points at the tenant that owns the product. If it
        # were trusted, the guarded view would answer successfully.
        g.active_tenant_id = sample_product.tenant_id
        g.active_tenant_request = id(object())  # a *finished* request's identity
        assert sample_product.tenant_id == sample_tenant.id

        actor = _actor(tenant_id=sample_tenant.id)

        @validate_tenant_ownership(Product)
        def view(product_id):
            return "should-not-be-reached"

        with patch("utils.tenant_security.current_user", actor), pytest.raises((NotFound, TenantIsolationError)):
            view(product_id=sample_product.id)


class TestCacheKeyScoping:
    def test_keys_differ_by_tenant_branch_and_arguments(self, app):
        from utils.cache_decorators import build_cache_key

        with app.test_request_context("/"):
            g.active_tenant_id = 1
            base = build_cache_key("w1e_fn", (7,), {"mode": "full"})

            g.active_tenant_id = 2
            other_tenant = build_cache_key("w1e_fn", (7,), {"mode": "full"})

            g.active_tenant_id = 1
            g.active_branch_id = 5
            other_branch = build_cache_key("w1e_fn", (7,), {"mode": "full"})
            del g.active_branch_id

            other_args = build_cache_key("w1e_fn", (8,), {"mode": "full"})
            other_kwargs = build_cache_key("w1e_fn", (7,), {"mode": "limited"})
            same_again = build_cache_key("w1e_fn", (7,), {"mode": "full"})

        assert len({base, other_tenant, other_branch, other_args, other_kwargs}) == 5
        assert same_again == base

    def test_key_is_a_digest_that_never_contains_raw_secrets(self, app):
        from utils.cache_decorators import build_cache_key

        secret = "Bearer-9f3aC1!SuperSecretToken"
        with app.test_request_context("/"):
            g.active_tenant_id = 1
            key = build_cache_key("w1e_fn", (secret,), {"token": secret})

        assert secret not in key
        assert re.fullmatch(r"w1e_fn:[0-9a-f]{64}", key)

    def test_cache_result_hits_only_within_the_same_scope(self, app):
        from utils.performance import cache_result

        store: dict[str, object] = {}
        calls: list[tuple[int, int]] = []

        @cache_result(timeout=60)
        def compute(tenant_marker, value):
            calls.append((tenant_marker, value))
            return tenant_marker * 100 + value

        def _fake_get(key):
            return store.get(key)

        def _fake_set(key, value, timeout=None):
            store[key] = value

        with (
            app.test_request_context("/"),
            patch("extensions.cache.get", side_effect=_fake_get),
            patch("extensions.cache.set", side_effect=_fake_set),
        ):
            g.active_tenant_id = 1
            assert compute(1, 2) == 102
            assert compute(1, 2) == 102  # hit: no second source call
            assert calls == [(1, 2)]

            g.active_tenant_id = 2
            assert compute(1, 2) == 102  # miss: different tenant scope
            assert calls == [(1, 2), (1, 2)]

            g.active_tenant_id = 1
            assert compute(1, 3) == 103  # miss: different arguments
            assert calls == [(1, 2), (1, 2), (1, 3)]


class TestProfilePasswordUpdate:
    def test_password_is_hashed_through_user_set_password(self, auth_client, db_session, sample_user):
        from models import User

        old_hash = sample_user.password_hash
        response = auth_client.post(
            "/my-profile/update",
            data={
                "current_password": "password123",
                "new_password": _NEW_PASSWORD,
                "confirm_password": _NEW_PASSWORD,
            },
            follow_redirects=False,
        )
        assert response.status_code == 302

        db_session.refresh(sample_user)
        new_hash = sample_user.password_hash
        assert new_hash != old_hash

        reference = User()
        reference.set_password(_NEW_PASSWORD)
        assert new_hash.split("$")[0] == reference.password_hash.split("$")[0] == "pbkdf2:sha256:600000"
        assert len(new_hash.split("$")[1]) == 16  # salt_length=16 from set_password
        assert check_password_hash(new_hash, _NEW_PASSWORD)
        assert not check_password_hash(new_hash, "password123")


class TestTenantUserAntiEscalation:
    @pytest.fixture
    def w1e_admin(self, client, db_session, sample_tenant, sample_branch):
        from models import Permission, Role, User

        unique = uuid.uuid4().hex[:8]
        perm = db_session.query(Permission).filter_by(code="manage_users").first()
        if perm is None:
            perm = Permission(code="manage_users", name="Manage users", name_ar="إدارة المستخدمين", category="test")
            db_session.add(perm)
            db_session.flush()
        role = Role(name=f"W1E Admin {unique}", slug=f"w1e_admin_{unique}", is_active=True, permissions=[perm])
        db_session.add(role)
        db_session.flush()
        admin = User(
            username=f"w1eadmin_{unique}",
            email=f"w1eadmin-{unique}@example.com",
            full_name="W1E Tenant Admin",
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
            role_id=role.id,
            is_active=True,
        )
        admin.set_password("Str0ng@Pass123")
        db_session.add(admin)
        db_session.commit()
        with client:
            client.post(
                "/auth/login",
                data={"username": admin.username, "password": "Str0ng@Pass123"},
                follow_redirects=True,
            )
        return SimpleNamespace(client=client, admin=admin, tenant=sample_tenant, branch=sample_branch)

    @pytest.fixture
    def w1e_role(self, db_session):
        from models import Role

        role = Role(name=f"W1E Member {uuid.uuid4().hex[:6]}", slug=_unique("w1e_member"), is_active=True)
        db_session.add(role)
        db_session.commit()
        return role

    @staticmethod
    def _role(db_session, slug):
        from models import Role

        role = db_session.query(Role).filter_by(slug=slug).first()
        if role is None:
            role = Role(name=f"W1E {slug}", slug=slug, is_active=True)
            db_session.add(role)
            db_session.commit()
        return role

    @staticmethod
    def _payload(role_id, username, branch_id, **extra):
        from utils.username_policy import tenant_username_prefix

        tenant = extra.pop("_tenant", None)
        prefix = tenant_username_prefix(tenant) if tenant else "W1E"
        # The username policy accepts letters, digits and underscores only.
        local = re.sub(r"[^A-Za-z0-9_]", "_", username)
        payload = {
            "username": f"{prefix}_{local}",
            "email": f"{local}@example.com",
            "password": "Password9!Zq",
            "role_id": role_id,
            "branch_id": branch_id,
            "is_active": "1",
        }
        payload.update(extra)
        return payload

    @pytest.mark.parametrize("platform_slug", ["owner", "developer", "super_admin"])
    def test_create_with_platform_role_is_refused(self, w1e_admin, db_session, w1e_role, platform_slug):
        platform = self._role(db_session, platform_slug)
        response = w1e_admin.client.post(
            "/users/create",
            data=self._payload(platform.id, _unique("esc"), w1e_admin.branch.id, _tenant=w1e_admin.tenant),
            follow_redirects=False,
        )
        assert response.status_code == 403

    def test_create_with_out_of_scope_branch_is_refused(self, w1e_admin, w1e_role):
        response = w1e_admin.client.post(
            "/users/create",
            data=self._payload(w1e_role.id, _unique("branch"), 987654321, _tenant=w1e_admin.tenant),
            follow_redirects=False,
        )
        assert response.status_code == 403

    def test_create_ignores_a_foreign_tenant_form_value(self, w1e_admin, db_session, w1e_role):
        from models import User

        payload = self._payload(w1e_role.id, _unique("foreignform"), w1e_admin.branch.id, _tenant=w1e_admin.tenant)
        payload["tenant_id"] = 987654321
        response = w1e_admin.client.post("/users/create", data=payload, follow_redirects=False)
        assert response.status_code == 302
        created = db_session.query(User).filter_by(username=payload["username"]).one()
        assert created.tenant_id == w1e_admin.tenant.id
        assert created.is_owner is False

    def test_shared_form_helper_refuses_a_foreign_target_tenant(self, app, w1e_admin, db_session, w1e_role):
        from models import Tenant
        from routes.users import _resolve_and_validate_user_form

        # Build a real foreign tenant row so the refusal is about ownership,
        # not about a missing id.
        other = Tenant(
            name=f"W1E Foreign {uuid.uuid4().hex[:6]}",
            name_ar="أخرى",
            slug=_unique("w1e-foreign-tenant"),
            email=f"{_unique('w1e-foreign-tenant')}@example.com",
            country="AE",
            subscription_plan="basic",
        )
        db_session.add(other)
        db_session.commit()

        with app.test_request_context("/"), patch("routes.users.current_user", w1e_admin.admin):
            with pytest.raises(Forbidden, match="foreign-tenant"):
                _resolve_and_validate_user_form(
                    role_id=w1e_role.id,
                    branch_id=w1e_admin.branch.id,
                    password="Password9!Zq",
                    current_level=0,
                    roles=[w1e_role],
                    target_tenant_id=other.id,
                    password_required=True,
                )
            role, error = _resolve_and_validate_user_form(
                role_id=w1e_role.id,
                branch_id=w1e_admin.branch.id,
                password="Password9!Zq",
                current_level=0,
                roles=[w1e_role],
                target_tenant_id=w1e_admin.tenant.id,
                password_required=True,
            )
        assert role is w1e_role
        assert error is None

    def test_edit_with_platform_role_is_refused(self, w1e_admin, db_session, w1e_role):
        from models import User

        target = User(
            username=_unique("w1e-target"),
            email=f"{_unique('w1e-target')}@example.com",
            full_name="W1E Target",
            tenant_id=w1e_admin.tenant.id,
            branch_id=w1e_admin.branch.id,
            role_id=w1e_role.id,
            is_active=True,
        )
        target.set_password("Str0ng@Pass123")
        db_session.add(target)
        db_session.commit()

        platform = self._role(db_session, "developer")
        response = w1e_admin.client.post(
            f"/users/{target.id}/edit",
            data={"email": target.email, "role_id": platform.id, "branch_id": w1e_admin.branch.id, "is_active": "1"},
            follow_redirects=False,
        )
        assert response.status_code == 403
        db_session.refresh(target)
        assert target.role_id == w1e_role.id

    def test_compliant_creation_succeeds(self, w1e_admin, db_session, w1e_role):
        from models import User

        payload = self._payload(w1e_role.id, _unique("ok"), w1e_admin.branch.id, _tenant=w1e_admin.tenant)
        response = w1e_admin.client.post("/users/create", data=payload, follow_redirects=False)
        assert response.status_code == 302
        created = db_session.query(User).filter_by(username=payload["username"]).one()
        assert created.tenant_id == w1e_admin.tenant.id
        assert created.branch_id == w1e_admin.branch.id
        assert created.is_owner is False


class TestPayrollEmployeeScope:
    @staticmethod
    def _employee(*, tenant_id=2, branch_id=3):
        return SimpleNamespace(id=12, tenant_id=tenant_id, branch_id=branch_id, name="W1E Employee")

    @staticmethod
    def _guard(actor, employee):
        from services.payroll_service import PayrollService

        return PayrollService._assert_employee_in_actor_scope(actor, employee)

    def test_tenantless_non_owner_actor_is_refused(self):
        actor = _actor(tenant_id=None, branch_id=None)
        with pytest.raises(ValueError, match="شركة نشطة"):
            self._guard(actor, self._employee())

    def test_global_owner_keeps_cross_tenant_authority(self):
        owner = _actor(tenant_id=None, branch_id=None, is_owner=True)
        # No exception: the owner may legitimately work on an employee in any
        # tenant/branch.
        self._guard(owner, self._employee(tenant_id=77, branch_id=88))

    def test_cross_tenant_employee_is_refused(self):
        actor = _actor(tenant_id=2, branch_id=3)
        with pytest.raises(ValueError, match="شركتك النشطة"):
            self._guard(actor, self._employee(tenant_id=9, branch_id=3))

    def test_cross_branch_employee_is_refused(self):
        actor = _actor(tenant_id=2, branch_id=3)
        with pytest.raises(ValueError, match="فرع آخر"):
            self._guard(actor, self._employee(tenant_id=2, branch_id=4))

    def test_matching_scope_proceeds(self):
        actor = _actor(tenant_id=2, branch_id=3)
        self._guard(actor, self._employee(tenant_id=2, branch_id=3))

    def test_create_advance_entry_point_uses_the_fail_closed_guard(self):
        from services.payroll_service import PayrollService

        with (
            patch("services.payroll_service.Employee.query") as query,
            patch("services.payroll_service.post_or_fail") as post,
        ):
            query.get_or_404.return_value = self._employee()
            with pytest.raises(ValueError, match="شركة نشطة"):
                PayrollService.create_advance(12, "500", "loan", user_id=1, actor_user=_actor(tenant_id=None))
        post.assert_not_called()
