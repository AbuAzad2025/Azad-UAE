"""Tenant user creation/update — isolation and anti-escalation guards (D5)."""

from __future__ import annotations

import uuid

import pytest

from models import Permission, Role, User


def _unique(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _tenant_username(tenant, tag):
    from utils.username_policy import tenant_username_prefix

    return f"{tenant_username_prefix(tenant)}_{tag}_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def tenant_admin_client(client, db_session, sample_tenant):
    """A real tenant-scoped admin with manage_users permission."""
    perm = db_session.query(Permission).filter_by(code="manage_users").first()
    if perm is None:
        perm = Permission(code="manage_users", name="Manage users", name_ar="إدارة المستخدمين", category="test")
        db_session.add(perm)
    role = db_session.query(Role).filter_by(slug="qa_manager").first()
    if role is None:
        role = Role(name="QA Manager", slug="qa_manager", is_active=True, permissions=[perm])
        db_session.add(role)
        db_session.flush()
    user = User(
        username=_unique("qa_admin"),
        email=f"{_unique('qa')}@example.com",
        full_name="QA Tenant Admin",
        tenant_id=sample_tenant.id,
        role_id=role.id,
        is_active=True,
    )
    user.set_password("Str0ng@Pass123")
    db_session.add(user)
    db_session.commit()
    with client:
        client.post(
            "/auth/login",
            data={"username": user.username, "password": "Str0ng@Pass123"},
            follow_redirects=True,
        )
    return client


@pytest.fixture
def compliant_role(db_session):
    role = db_session.query(Role).filter_by(slug="qa_tenant_role").first()
    if role is None:
        role = Role(name="QA Tenant Role", slug="qa_tenant_role", is_active=True)
        db_session.add(role)
        db_session.commit()
    return role


def _platform_role(db_session, slug):
    role = db_session.query(Role).filter_by(slug=slug).first()
    if role is None:
        role = Role(name=f"QA {slug}", slug=slug, is_active=True)
        db_session.add(role)
        db_session.commit()
    return role


def _create_payload(role_id, username, sample_branch, **extra):
    payload = {
        "username": username,
        "email": f"{username}@example.com",
        "password": "Password1!@#xy",
        "role_id": role_id,
        "branch_id": sample_branch.id,
        "is_active": "1",
    }
    payload.update(extra)
    return payload


class TestTenantUserAntiEscalation:
    @pytest.mark.parametrize("platform_slug", ["owner", "developer", "super_admin"])
    def test_cannot_create_platform_role(
        self, tenant_admin_client, db_session, sample_tenant, compliant_role, sample_branch, platform_slug
    ):
        role = _platform_role(db_session, platform_slug)
        resp = tenant_admin_client.post(
            "/users/create",
            data=_create_payload(role.id, _tenant_username(sample_tenant, "esc"), sample_branch),
            follow_redirects=False,
        )
        assert resp.status_code == 403

    def test_cannot_set_global_owner_flag(
        self, tenant_admin_client, db_session, sample_tenant, compliant_role, sample_branch
    ):
        username = _tenant_username(sample_tenant, "ownerflag")
        resp = tenant_admin_client.post(
            "/users/create",
            data=_create_payload(compliant_role.id, username, sample_branch, is_owner="on"),
            follow_redirects=False,
        )
        assert resp.status_code == 302
        created = db_session.query(User).filter_by(username=username).one()
        # The form value is ignored; tenant creation always forces is_owner=False.
        assert created.is_owner is False

    def test_foreign_tenant_id_is_ignored(
        self, tenant_admin_client, db_session, sample_tenant, compliant_role, sample_branch
    ):
        username = _tenant_username(sample_tenant, "foreign")
        # No foreign tenant row is needed: the form value is never read.
        resp = tenant_admin_client.post(
            "/users/create",
            data=_create_payload(compliant_role.id, username, sample_branch, tenant_id=987654321),
            follow_redirects=False,
        )
        assert resp.status_code == 302
        created = db_session.query(User).filter_by(username=username).one()
        assert created.tenant_id == sample_tenant.id

    def test_out_of_scope_branch_is_refused(
        self, tenant_admin_client, db_session, sample_tenant, compliant_role, sample_branch
    ):
        resp = tenant_admin_client.post(
            "/users/create",
            data=_create_payload(
                compliant_role.id, _tenant_username(sample_tenant, "branch"), sample_branch, branch_id=987654321
            ),
            follow_redirects=False,
        )
        assert resp.status_code == 403

    def test_cannot_elevate_existing_user_to_platform_role(
        self, tenant_admin_client, db_session, sample_tenant, compliant_role, sample_branch
    ):
        username = _tenant_username(sample_tenant, "target")
        target = User(
            username=username,
            email=f"{username}@example.com",
            tenant_id=sample_tenant.id,
            role_id=compliant_role.id,
            branch_id=sample_branch.id,
            is_active=True,
        )
        target.set_password("Str0ng@Pass123")
        db_session.add(target)
        db_session.commit()

        platform = _platform_role(db_session, "developer")
        resp = tenant_admin_client.post(
            f"/users/{target.id}/edit",
            data={
                "email": target.email,
                "role_id": platform.id,
                "branch_id": sample_branch.id,
                "is_active": "1",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 403
        db_session.refresh(target)
        assert target.role_id == compliant_role.id

    def test_compliant_tenant_creation_succeeds(
        self, tenant_admin_client, db_session, sample_tenant, compliant_role, sample_branch
    ):
        username = _tenant_username(sample_tenant, "ok")
        resp = tenant_admin_client.post(
            "/users/create",
            data=_create_payload(compliant_role.id, username, sample_branch),
            follow_redirects=False,
        )
        assert resp.status_code == 302, resp.get_data(as_text=True)[-1200:]
        created = db_session.query(User).filter_by(username=username).one()
        assert created.tenant_id == sample_tenant.id
        assert created.is_owner is False
