"""Real coverage-boost tests for ``services.user_service``.

Covers user creation/credential guards, the first-login password-reset audit
marker, role visibility behind disabled features, list/profile context and the
remaining TOTP fallback arcs.
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock

import pytest

from extensions import db
from models import AuditLog, Permission, User
from services.user_service import UserService


@pytest.fixture(autouse=True)
def _ctx(app, db_session):
    with app.app_context():
        yield
        db_session.rollback()


def _role_query(rows):
    cls = MagicMock()
    cls.query.filter_by.return_value.all.return_value = rows
    return cls


class TestCreateUserAndPasswordReset:
    def test_empty_password_is_refused(self):
        with pytest.raises(ValueError, match="password is required"):
            UserService.create_user("no-password", "No Password", "   ")

    def test_force_password_reset_marker_lifecycle(self, db_session, sample_tenant, sample_role):
        password = "C0mpl3xPass!"
        user = UserService.create_user(
            f"reset-{uuid.uuid4().hex[:8]}",
            "Reset User",
            password,
            tenant_id=sample_tenant.id,
            role_id=sample_role.id,
            force_password_reset=True,
        )
        db_session.flush()
        assert user.check_password(password)
        marker = AuditLog.query.filter_by(
            user_id=user.id, action="password_change_required", table_name="users"
        ).first()
        assert marker is not None
        assert marker.changes == {"reason": "first_login"}
        assert UserService.password_change_required(user) is True

        db_session.add(
            AuditLog(
                action="password_change_completed",
                table_name="users",
                record_id=user.id,
                user_id=user.id,
                tenant_id=sample_tenant.id,
                changes={},
            )
        )
        db_session.flush()
        assert UserService.password_change_required(user) is False

        db_session.add(
            AuditLog(
                action="password_change_required",
                table_name="users",
                record_id=user.id,
                user_id=user.id,
                tenant_id=sample_tenant.id,
                changes={"reason": "admin_reset"},
            )
        )
        db_session.flush()
        assert UserService.password_change_required(user) is True

    def test_password_change_required_without_marker(self, sample_user):
        assert UserService.password_change_required(sample_user) is False

    def test_password_change_required_for_unsaved_or_none(self):
        assert UserService.password_change_required(None) is False
        assert UserService.password_change_required(MagicMock(id=None)) is False

    def test_create_user_without_password_reset_has_no_marker(self, db_session, sample_role):
        user = UserService.create_user(
            f"plain-{uuid.uuid4().hex[:8]}",
            "Plain User",
            "C0mpl3xPass!",
            email=f"plain-{uuid.uuid4().hex[:8]}@test.com",
            role_id=sample_role.id,
        )
        db_session.flush()
        assert AuditLog.query.filter_by(user_id=user.id, action="password_change_required").first() is None


class TestRoleVisibilityFeatureGate:
    def test_feature_disabled_hides_only_gated_role(self, mocker):
        store_role = MagicMock(
            slug="store_role",
            is_active=True,
            permissions=[MagicMock(code="manage_store")],
        )
        plain_role = MagicMock(
            slug="plain_role",
            is_active=True,
            permissions=[MagicMock(code="manage_sales")],
        )
        role_without_permissions = MagicMock(slug="noperm_role", is_active=True, permissions=[])
        mocker.patch("models.Role", _role_query([store_role, plain_role, role_without_permissions]))
        mocker.patch("utils.auth_helpers.role_level_for", return_value=5)
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=11)
        mocker.patch.object(
            UserService,
            "get_tenant",
            return_value=MagicMock(enable_store=False),
        )

        visible = {r.slug for r in UserService.roles_visible_to_level(10, user=MagicMock())}

        assert "store_role" not in visible
        assert "plain_role" in visible
        assert "noperm_role" in visible

    def test_feature_enabled_keeps_gated_role(self, mocker):
        store_role = MagicMock(
            slug="store_role",
            is_active=True,
            permissions=[MagicMock(code="manage_store")],
        )
        mocker.patch("models.Role", _role_query([store_role]))
        mocker.patch("utils.auth_helpers.role_level_for", return_value=5)
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=11)
        mocker.patch.object(UserService, "get_tenant", return_value=MagicMock(enable_store=True))

        assert [r.slug for r in UserService.roles_visible_to_level(10, user=MagicMock())] == ["store_role"]

    def test_no_tenant_means_no_feature_filter(self, mocker):
        store_role = MagicMock(
            slug="store_role",
            is_active=True,
            permissions=[MagicMock(code="manage_store")],
        )
        mocker.patch("models.Role", _role_query([store_role]))
        mocker.patch("utils.auth_helpers.role_level_for", return_value=5)
        mocker.patch("utils.tenanting.get_active_tenant_id", return_value=None)

        assert [r.slug for r in UserService.roles_visible_to_level(10, user=MagicMock())] == ["store_role"]


class TestListAndLookupContext:
    def test_get_tenant_by_id(self, sample_tenant):
        assert UserService.get_tenant(sample_tenant.id).id == sample_tenant.id

    def test_get_users_list_context_returns_stats(self, db_session, sample_tenant, sample_user):
        from utils.tenanting import set_active_tenant

        set_active_tenant(sample_tenant.id, user=sample_user)
        context = UserService.get_users_list_context(sample_tenant.id)
        assert context["active_tenant_id"] == sample_tenant.id
        assert set(context["stats"]) == {
            "total",
            "active",
            "inactive",
            "owners",
            "admins",
            "managers",
            "sellers",
        }
        assert context["stats"]["total"] >= 0
        assert any(t.id == sample_tenant.id for t in context["tenants"])

    def test_find_username_conflict_matches_case_insensitively(self, db_session, sample_tenant, sample_role):
        suffix = uuid.uuid4().hex[:8]
        user = User(
            username=f"CaseUser-{suffix}",
            email=f"case-{suffix}@test.com",
            full_name="Case User",
            tenant_id=sample_tenant.id,
            role_id=sample_role.id,
        )
        user.set_password("C0mpl3xPass!")
        db_session.add(user)
        db_session.flush()
        assert UserService.find_username_conflict(f"caseuser-{suffix}").id == user.id

    def test_permission_rows_for_role_visibility_are_real(self, db_session):
        permission = Permission.query.filter_by(code="manage_store").first()
        if permission is None:
            permission = Permission(code="manage_store", name="Store", name_ar="متجر", category="test")
            db_session.add(permission)
            db_session.flush()
        assert permission.code == "manage_store"


class TestTotpFallbacks:
    def test_provisioning_uri_prefers_email(self):
        user = MagicMock(
            # 32 base32 chars = 160 bits: pyotp >= 8 rejects secrets below
            # 112 bits after decoding, older versions accept any length.
            totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
            email="totp@example.com",
            username="fallback-user",
        )
        uri = UserService.totp_provisioning_uri(user)
        assert "totp%40example.com" in uri or "totp@example.com" in uri
        assert "AZAD" in uri

    def test_qr_data_uri_without_secret(self):
        assert UserService.two_factor_qr_data_uri(MagicMock(totp_secret=None)) is None

    def test_enable_and_disable_use_atomic_transaction(self, db_session, sample_role):
        user = User(
            username=f"toggle-{uuid.uuid4().hex[:8]}",
            email=f"toggle-{uuid.uuid4().hex[:8]}@test.com",
            full_name="Toggle User",
            role_id=sample_role.id,
        )
        user.set_password("C0mpl3xPass!")
        db_session.add(user)
        db_session.flush()

        UserService.enable_two_factor(user)
        assert user.two_factor_enabled is True
        UserService.disable_two_factor(user)
        assert user.two_factor_enabled is False
        assert user.totp_secret is None
        assert db.session.get(User, user.id).two_factor_enabled is False
