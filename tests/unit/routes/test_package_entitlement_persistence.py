"""Package activation must persist — and must not block compliant tenants."""

from __future__ import annotations

import uuid


def _slug(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _flashes(client):
    """Flash messages queued by the last request, for failure diagnostics."""
    with client.session_transaction() as session:
        return session.get("_flashes", [])


def test_owner_sync_package_persists_to_fresh_session(owner_client, db_session, sample_tenant):
    """The owner 'sync package' action owns a commit boundary (D1)."""
    from sqlalchemy import text

    from extensions import db
    from models.package import Package

    package = Package(
        name_ar="باقة اختبار",
        name_en="Probe",
        slug=_slug("probe-pkg"),
        price=10,
        is_active=True,
        enable_maintenance=True,
        max_users=8,
    )
    db_session.add(package)
    sample_tenant.subscription_plan = package.slug
    sample_tenant.enable_maintenance = False
    sample_tenant.max_users = 2
    db_session.commit()

    resp = owner_client.post(f"/owner/tenants/{sample_tenant.id}/sync-package", follow_redirects=False)
    assert resp.status_code == 302, resp.get_data(as_text=True)[:900]

    # A brand-new connection can only see committed data, not a stale flush.
    with db.engine.connect() as connection:
        row = connection.execute(
            text("SELECT enable_maintenance, max_users FROM tenants WHERE id = :id"),
            {"id": sample_tenant.id},
        ).one()
    assert bool(row.enable_maintenance) is True
    assert row.max_users == 8


def test_compliant_tenant_user_creation_within_quota_is_not_blocked(
    auth_client, db_session, sample_tenant, sample_user, sample_branch
):
    """One slot left in the package: creation succeeds (no false block)."""
    from models import Permission, Role, User

    perm = db_session.query(Permission).filter_by(code="manage_users").first()
    if perm is None:
        perm = Permission(code="manage_users", name="Manage users", name_ar="إدارة المستخدمين", category="test")
        db_session.add(perm)
        db_session.flush()
    if perm not in sample_user.role.permissions:
        sample_user.role.permissions.append(perm)
    role = db_session.query(Role).filter_by(slug="qa_tenant_role").first()
    if role is None:
        role = Role(name="QA Tenant Role", slug="qa_tenant_role", is_active=True)
        db_session.add(role)
    sample_tenant.max_users = 2
    db_session.commit()

    from utils.username_policy import tenant_username_prefix

    username = f"{tenant_username_prefix(sample_tenant)}_qa{_slug('u')[-8:]}"
    resp = auth_client.post(
        "/users/create",
        data={
            "username": username,
            "email": f"{username}@example.com",
            "password": "Password1!@#xy",
            "role_id": role.id,
            "branch_id": sample_branch.id,
            "is_active": "1",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302, resp.get_data(as_text=True)[:900]
    created = db_session.query(User).filter_by(username=username).one()
    assert created.tenant_id == sample_tenant.id


def test_platform_owner_can_provision_users_beyond_tenant_quota(owner_client, db_session, sample_tenant, sample_branch):
    """Owner-panel provisioning stays available regardless of tenant quota (D4)."""
    from models import Role, User

    role = db_session.query(Role).filter_by(slug="qa_tenant_role").first()
    if role is None:
        role = Role(name="QA Tenant Role", slug="qa_tenant_role", is_active=True)
        db_session.add(role)
    sample_tenant.max_users = 1
    db_session.commit()

    # Earlier tests in the slice can leave a deleted instance in the shared
    # scoped session; adding a new User then raises InvalidRequestError before
    # the route does anything. Start the request from a clean session.
    db_session.remove()

    username = _slug("op")
    resp = owner_client.post(
        "/owner/users/create",
        data={
            "username": username,
            "email": f"{username}@example.com",
            "password": "Password1!@#xy",
            "role_id": role.id,
            "tenant_id": sample_tenant.id,
            "branch_id": sample_branch.id,
            "is_active": "on",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302, _flashes(owner_client)
    assert db_session.query(User).filter_by(username=username).one().tenant_id == sample_tenant.id
