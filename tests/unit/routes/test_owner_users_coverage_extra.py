"""Focused coverage tests for routes/owner/users.py.

Exercises every route and helper branch (success and failure paths,
permission/validation guards, tenant/branch resolution, role lifecycle and
audit writes) through the real Flask test client with owner permissions.
Only service/DB boundaries are mocked.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

import pytest

from routes.owner import owner_bp
from tests.unit.routes.conftest import _chain_query


def _role(slug="seller", role_id=2, is_active=True):
    r = MagicMock()
    r.slug = slug
    r.id = role_id
    r.is_active = is_active
    r.users = MagicMock()
    r.users.count.return_value = 0
    return r


def _user(**kw):
    u = MagicMock()
    u.id = kw.get("id", 5)
    u.username = kw.get("username", "panel-user")
    u.email = kw.get("email", "user@test.com")
    u.full_name = kw.get("full_name", "Full Name")
    u.is_owner = kw.get("is_owner", False)
    u.is_active = kw.get("is_active", True)
    u.tenant_id = kw.get("tenant_id", 1)
    u.role_id = kw.get("role_id", 2)
    u.branch_id = kw.get("branch_id")
    u.set_password = MagicMock()
    return u


def _permission(code, pid=1):
    p = MagicMock()
    p.id = pid
    p.code = code
    return p


@contextmanager
def _ctx(**over):
    """Patch all boundaries for routes.owner.users.

    Override knobs: role, user, branch, branch_tenant, role_conflict,
    permissions, global_owner, role_level, role_level_for, need_branch,
    conflict, atomic_exc, may_null.
    """
    role = over.get("role") or _role()
    user = over.get("user") or _user()
    branch = over.get("branch", "absent")
    branch_tenant = over.get("branch_tenant", 1)
    role_conflict = over.get("role_conflict")

    role_cls = MagicMock(name="Role")
    role_cls.query = _chain_query(first=role_conflict)

    perm_cls = MagicMock(name="Permission")
    perm_cls.query = _chain_query(all=over.get("permissions", []))

    branch_cls = MagicMock(name="Branch")

    def _db_get(model, pk):
        if model is branch_cls:
            if branch == "absent":
                return None
            b = MagicMock()
            b.id = pk
            b.is_active = over.get("branch_active", True)
            b.tenant_id = branch_tenant
            return b
        if model is role_cls:
            return over.get("fetched_role", role)
        return MagicMock()

    mock_db = MagicMock()
    mock_db.session.get.side_effect = _db_get

    atomic = MagicMock()
    atomic.return_value.__enter__ = MagicMock(return_value=None)
    atomic.return_value.__exit__ = MagicMock(return_value=False)
    if over.get("atomic_exc"):
        atomic.return_value.__enter__.side_effect = RuntimeError("atomic boom")

    entity = over.get("user") or _user()
    user_cls = MagicMock(name="User")
    user_cls.return_value = entity

    specs = [
        patch("routes.owner.users.render_template", return_value="ok"),
        patch("routes.owner.users.url_for", return_value="/owner/users-list"),
        patch("routes.owner.users.db", mock_db),
        patch("routes.owner.users.User", user_cls),
        patch("routes.owner.users.get_active_tenant_id", return_value=1),
        patch("routes.owner.users.role_level_for_user", return_value=100),
        patch("routes.owner.users.role_level_for", return_value=over.get("role_level_for", 10)),
        patch("routes.owner.users.atomic_transaction", atomic),
        patch("routes.owner.users._invalidate_owner_changes"),
        patch("models.Role", role_cls),
        patch("models.Permission", perm_cls),
        patch("models.Branch", branch_cls),
        patch("services.user_service.UserService.creatable_roles", return_value=[role]),
        patch("services.user_service.UserService.roles_visible_to_level", return_value=[role]),
        patch("services.user_service.UserService.tenant_branches", return_value=[]),
        patch("services.user_service.UserService.active_tenants", return_value=[]),
        patch("services.user_service.UserService.get_role", return_value=role),
        patch(
            "services.user_service.UserService.find_username_conflict_in_tenant",
            return_value=over.get("conflict"),
        ),
        patch("services.user_service.UserService.get_user_or_404", return_value=user),
        patch(
            "services.user_service.UserService.get_users_list_context",
            return_value={"users": [], "stats": {}, "active_tenant_id": 1, "tenants": []},
        ),
        patch(
            "services.user_service.UserService.user_profile_context",
            return_value={"stats": {}, "recent_sales": [], "recent_audits": []},
        ),
        patch(
            "services.role_service.RoleService.get_roles_permissions_context",
            return_value={
                "roles": [],
                "permissions": [],
                "perm_categories": [],
                "role_user_counts": {},
            },
        ),
        patch("utils.branching.role_requires_branch", return_value=over.get("need_branch", False)),
        patch("utils.auth_helpers.is_global_owner_user", return_value=over.get("global_owner", True)),
        patch("utils.auth_helpers.user_may_have_null_tenant", return_value=over.get("may_null", False)),
        patch("utils.auth_helpers.enforce_company_user_tenant"),
        patch("utils.password_validator.PasswordValidator.validate", return_value=(True, [])),
        patch("utils.field_validators.normalize_user_email_required", return_value="a@b.com"),
    ]
    with ExitStack() as stack:
        for spec in specs:
            stack.enter_context(spec)
        yield {"role": role, "user": user, "db": mock_db, "atomic": atomic, "user_cls": user_cls}


@pytest.fixture
def client_owner(app_factory, bypass_owner_auth):
    return app_factory(owner_bp).test_client()


def _valid_create(**extra):
    data = {"username": "newuser", "email": "a@b.com", "password": "Str0ng!Pass1", "role_id": "2"}
    data.update(extra)
    return data


def _valid_edit(**extra):
    data = {"username": "edited", "email": "a@b.com", "role_id": "2"}
    data.update(extra)
    return data


# ── Pure helpers (None branches) ───────────────────────────────────────────────


class TestHelpers:
    def test_user_snapshot_none(self):
        from routes.owner.users import _user_snapshot

        assert _user_snapshot(None) is None

    def test_role_snapshot_none(self):
        from routes.owner.users import _role_snapshot

        assert _role_snapshot(None) is None


# ── users_list / profile / roles page ──────────────────────────────────────────


class TestReadOnlyRoutes:
    def test_users_list(self, client_owner):
        with _ctx():
            assert client_owner.get("/owner/users-list").status_code == 200

    def test_user_profile(self, client_owner):
        with _ctx():
            assert client_owner.get("/owner/users/5/profile").status_code == 200

    def test_roles_permissions(self, client_owner):
        with _ctx():
            assert client_owner.get("/owner/roles-permissions").status_code == 200

    def test_create_get_with_and_without_preselect(self, client_owner):
        with _ctx():
            assert client_owner.get("/owner/users/create").status_code == 200
            assert client_owner.get("/owner/users/create?tenant_id=3").status_code == 200

    def test_edit_get(self, client_owner):
        with _ctx():
            assert client_owner.get("/owner/users/5/edit").status_code == 200


# ── create_user ────────────────────────────────────────────────────────────────


class TestCreateUser:
    def test_success_global_owner_null_tenant(self, client_owner):
        with _ctx(may_null=True):
            resp = client_owner.post("/owner/users/create", data=_valid_create(is_owner="on"))
        assert resp.status_code == 302

    def test_success_promoted_role_clears_tenant(self, client_owner):
        promoted = _role(slug="developer")
        with _ctx(role=promoted, may_null=True):
            resp = client_owner.post("/owner/users/create", data=_valid_create())
        assert resp.status_code == 302

    def test_success_non_global_owner_uses_active_tenant(self, client_owner):
        with _ctx(global_owner=False):
            resp = client_owner.post("/owner/users/create", data=_valid_create())
        assert resp.status_code == 302

    def test_global_owner_form_tenant(self, client_owner):
        with _ctx():
            resp = client_owner.post("/owner/users/create", data=_valid_create(tenant_id="7"))
        assert resp.status_code == 302

    def test_email_error(self, client_owner):
        from utils.field_validators import FieldValidationError

        with (
            _ctx(),
            patch(
                "utils.field_validators.normalize_user_email_required",
                side_effect=FieldValidationError("bad"),
            ),
        ):
            assert client_owner.post("/owner/users/create", data=_valid_create()).status_code == 200

    def test_missing_username_and_password(self, client_owner):
        with _ctx():
            resp = client_owner.post("/owner/users/create", data={"email": "a@b.com", "role_id": "2"})
        assert resp.status_code == 200

    def test_missing_role(self, client_owner):
        with _ctx():
            resp = client_owner.post("/owner/users/create", data={"username": "u", "password": "Str0ng!Pass1"})
        assert resp.status_code == 200

    def test_weak_password(self, client_owner):
        with (
            _ctx(),
            patch(
                "utils.password_validator.PasswordValidator.validate",
                return_value=(False, ["too short"]),
            ),
        ):
            resp = client_owner.post("/owner/users/create", data=_valid_create(password="weak"))
        assert resp.status_code == 200

    def test_role_not_found(self, client_owner):
        with _ctx(), patch("services.user_service.UserService.get_role", return_value=None):
            assert client_owner.post("/owner/users/create", data=_valid_create()).status_code == 200

    def test_username_conflict(self, client_owner):
        with _ctx(conflict=_user(username="dup")):
            assert client_owner.post("/owner/users/create", data=_valid_create(username="dup")).status_code == 200

    def test_branch_required(self, client_owner):
        with _ctx(need_branch=True):
            assert client_owner.post("/owner/users/create", data=_valid_create()).status_code == 200

    def test_role_level_too_high(self, client_owner):
        with _ctx(role_level_for=999):
            assert client_owner.post("/owner/users/create", data=_valid_create()).status_code == 200

    def test_branch_absent_invalid(self, client_owner):
        with _ctx(branch="absent"):
            resp = client_owner.post("/owner/users/create", data=_valid_create(branch_id="5"))
        assert resp.status_code == 200

    def test_branch_inactive(self, client_owner):
        with _ctx(branch="present", branch_active=False):
            resp = client_owner.post("/owner/users/create", data=_valid_create(branch_id="5"))
        assert resp.status_code == 200

    def test_branch_tenant_mismatch(self, client_owner):
        with _ctx(branch="present", branch_tenant=999):
            resp = client_owner.post("/owner/users/create", data=_valid_create(branch_id="5"))
        assert resp.status_code == 200

    def test_branch_valid(self, client_owner):
        with _ctx(branch="present", branch_tenant=1):
            resp = client_owner.post("/owner/users/create", data=_valid_create(branch_id="5"))
        assert resp.status_code == 302

    def test_platform_user_branch_cleared(self, client_owner):
        with _ctx(branch="present", branch_tenant=1, may_null=True):
            resp = client_owner.post("/owner/users/create", data=_valid_create(is_owner="on", branch_id="5"))
        assert resp.status_code == 302

    def test_generic_exception(self, client_owner):
        with (
            _ctx(),
            patch(
                "utils.field_validators.normalize_user_email_required",
                side_effect=RuntimeError("down"),
            ),
        ):
            assert client_owner.post("/owner/users/create", data=_valid_create()).status_code == 200


# ── edit_user ──────────────────────────────────────────────────────────────────


class TestEditUser:
    def test_success_with_new_password(self, client_owner):
        with _ctx():
            resp = client_owner.post("/owner/users/5/edit", data=_valid_edit(new_password="N3w!Str0ng1"))
        assert resp.status_code == 302

    def test_success_tenant_change_clears_branch(self, client_owner):
        target = _user(id=5, tenant_id=1)
        with _ctx(user=target):
            resp = client_owner.post("/owner/users/5/edit", data=_valid_edit(tenant_id="9"))
        assert resp.status_code == 302

    def test_success_user_without_tenant_falls_back(self, client_owner):
        target = _user(id=5, tenant_id=None)
        with _ctx(user=target):
            resp = client_owner.post("/owner/users/5/edit", data=_valid_edit())
        assert resp.status_code == 302

    def test_success_non_global_owner(self, client_owner):
        with _ctx(global_owner=False):
            assert client_owner.post("/owner/users/5/edit", data=_valid_edit()).status_code == 302

    def test_role_not_found(self, client_owner):
        with _ctx(), patch("services.user_service.UserService.get_role", return_value=None):
            assert client_owner.post("/owner/users/5/edit", data=_valid_edit()).status_code == 200

    def test_branch_required(self, client_owner):
        with _ctx(need_branch=True):
            assert client_owner.post("/owner/users/5/edit", data=_valid_edit()).status_code == 200

    def test_role_level_too_high(self, client_owner):
        with _ctx(role_level_for=999):
            assert client_owner.post("/owner/users/5/edit", data=_valid_edit()).status_code == 200

    def test_branch_invalid(self, client_owner):
        with _ctx(branch="absent"):
            assert client_owner.post("/owner/users/5/edit", data=_valid_edit(branch_id="5")).status_code == 200

    def test_email_error(self, client_owner):
        from utils.field_validators import FieldValidationError

        with (
            _ctx(),
            patch(
                "utils.field_validators.normalize_user_email_required",
                side_effect=FieldValidationError("bad"),
            ),
        ):
            assert client_owner.post("/owner/users/5/edit", data=_valid_edit()).status_code == 200

    def test_generic_exception(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.user_service.UserService.get_role",
                side_effect=RuntimeError("down"),
            ),
        ):
            assert client_owner.post("/owner/users/5/edit", data=_valid_edit()).status_code == 200


# ── delete_user ────────────────────────────────────────────────────────────────


class TestDeleteUser:
    def test_owner_blocked(self, client_owner):
        with _ctx(user=_user(id=9, is_owner=True)):
            assert client_owner.post("/owner/users/9/delete").status_code == 302

    def test_self_blocked(self, client_owner, bypass_owner_auth):
        me = _user(id=bypass_owner_auth.id, is_owner=False)
        with _ctx(user=me):
            assert client_owner.post(f"/owner/users/{me.id}/delete").status_code == 302

    def test_success(self, client_owner):
        with _ctx(user=_user(id=9)):
            assert client_owner.post("/owner/users/9/delete").status_code == 302

    def test_exception(self, client_owner):
        with _ctx(user=_user(id=9), atomic_exc=True):
            assert client_owner.post("/owner/users/9/delete").status_code == 302


# ── Role lifecycle ─────────────────────────────────────────────────────────────


class TestRoles:
    def test_create_role_success(self, client_owner):
        perms = [_permission("manage_sales", 1), _permission("view_reports", 2), _permission("manage_settings", 3)]
        with _ctx(permissions=perms):
            resp = client_owner.post(
                "/owner/roles/create",
                data={
                    "name": "Sales Lead",
                    "name_ar": "مسؤول مبيعات",
                    "slug": "sales_lead",
                    "description": "d",
                    "permission_ids": ["1", "2", "3", "abc"],
                },
            )
        assert resp.status_code == 302

    def test_create_role_no_permissions(self, client_owner):
        with _ctx():
            resp = client_owner.post("/owner/roles/create", data={"name": "No Perms", "slug": "no_perms"})
        assert resp.status_code == 302

    def test_create_role_invalid_name(self, client_owner):
        with _ctx():
            resp = client_owner.post("/owner/roles/create", data={"name": "", "slug": "valid_slug"})
        assert resp.status_code == 302

    def test_create_role_invalid_slug(self, client_owner):
        with _ctx():
            resp = client_owner.post("/owner/roles/create", data={"name": "Valid", "slug": "AB!"})
        assert resp.status_code == 302

    def test_create_role_conflict(self, client_owner):
        with _ctx(role_conflict=_role()):
            resp = client_owner.post("/owner/roles/create", data={"name": "Dup", "slug": "dup_slug"})
        assert resp.status_code == 302

    def test_create_role_exception(self, client_owner):
        with (
            _ctx(),
            patch(
                "routes.owner.users._validate_role_fields",
                side_effect=RuntimeError("boom"),
            ),
        ):
            assert client_owner.post("/owner/roles/create", data={"name": "N", "slug": "n_slug"}).status_code == 302

    def test_edit_role_not_found(self, client_owner):
        with _ctx(fetched_role=None):
            assert client_owner.post("/owner/roles/2/edit", data={"name": "N", "slug": "n_slug"}).status_code == 302

    def test_edit_role_protected_slug_change(self, client_owner):
        protected = _role(slug="owner")
        with _ctx(fetched_role=protected):
            resp = client_owner.post("/owner/roles/2/edit", data={"name": "N", "slug": "changed_slug"})
        assert resp.status_code == 302

    def test_edit_role_success(self, client_owner):
        with _ctx():
            resp = client_owner.post(
                "/owner/roles/2/edit",
                data={
                    "name": "Renamed",
                    "name_ar": "معاد",
                    "slug": "renamed_slug",
                    "description": "d",
                },
            )
        assert resp.status_code == 302

    def test_edit_role_exception(self, client_owner):
        with _ctx(atomic_exc=True):
            assert client_owner.post("/owner/roles/2/edit", data={"name": "N", "slug": "n_slug"}).status_code == 302

    def test_toggle_role_not_found(self, client_owner):
        with _ctx(fetched_role=None):
            assert client_owner.post("/owner/roles/2/toggle-active").status_code == 302

    def test_toggle_role_protected(self, client_owner):
        with _ctx(fetched_role=_role(slug="developer")):
            assert client_owner.post("/owner/roles/2/toggle-active").status_code == 302

    def test_toggle_role_success(self, client_owner):
        with _ctx():
            assert client_owner.post("/owner/roles/2/toggle-active").status_code == 302

    def test_toggle_role_exception(self, client_owner):
        with _ctx(atomic_exc=True):
            assert client_owner.post("/owner/roles/2/toggle-active").status_code == 302

    def test_delete_role_not_found(self, client_owner):
        with _ctx(fetched_role=None):
            assert client_owner.post("/owner/roles/2/delete").status_code == 302

    def test_delete_role_protected(self, client_owner):
        with _ctx(fetched_role=_role(slug="super_admin")):
            assert client_owner.post("/owner/roles/2/delete").status_code == 302

    def test_delete_role_has_users(self, client_owner):
        r = _role()
        r.users.count.return_value = 3
        with _ctx(fetched_role=r):
            assert client_owner.post("/owner/roles/2/delete").status_code == 302

    def test_delete_role_success(self, client_owner):
        with _ctx():
            assert client_owner.post("/owner/roles/2/delete").status_code == 302

    def test_delete_role_exception(self, client_owner):
        with _ctx(atomic_exc=True):
            assert client_owner.post("/owner/roles/2/delete").status_code == 302
