from __future__ import annotations

import uuid

import pytest


@pytest.fixture
def platform_owner_client(client, db_session):
    from models import Role, User

    unique = str(uuid.uuid4())[:8]
    role = db_session.query(Role).filter_by(slug="owner").first()
    if not role:
        role = Role(name="Owner", slug="owner", is_active=True)
        db_session.add(role)
        db_session.flush()
    user = User(
        username=f"powner-{unique}",
        email=f"powner-{unique}@example.com",
        full_name="Platform Owner",
        tenant_id=None,
        role_id=role.id,
        is_owner=True,
    )
    user.set_password("password123")
    db_session.add(user)
    db_session.commit()
    client.post(
        "/auth/login",
        data={"username": user.username, "password": "password123"},
        follow_redirects=False,
    )
    return client


@pytest.fixture
def no_perm_client(client, db_session, sample_tenant):
    from models import Role, User

    unique = str(uuid.uuid4())[:8]
    role = Role(name=f"Seller {unique}", slug=f"seller_{unique}", is_active=True)
    db_session.add(role)
    db_session.flush()
    user = User(
        username=f"seller-{unique}",
        email=f"seller-{unique}@example.com",
        full_name="Seller",
        tenant_id=sample_tenant.id,
        role_id=role.id,
    )
    user.set_password("password123")
    db_session.add(user)
    db_session.commit()
    client.post(
        "/auth/login",
        data={"username": user.username, "password": "password123"},
        follow_redirects=False,
    )
    return client


@pytest.fixture(autouse=True)
def _audit(mocker):
    return mocker.patch("routes.owner.maintenance.LoggingCore.log_audit")


_FIX = "/owner/maintenance/fix-cost-centers"
_GL = "/owner/maintenance/rebuild-gl-tree"


class TestCompanyAdminGuardContract:
    def test_anonymous_gets_404(self, client):
        assert client.post(_FIX, data={}).status_code == 404

    def test_platform_owner_is_allowed(self, platform_owner_client, mocker):
        # These endpoints are platform-global: rebuild-gl-tree rewrites the
        # chart of accounts for every active tenant, fix-cost-centers issues
        # DDL, and cleanup-test-dbs drops databases. They used to be gated by
        # @company_admin_required, which permitted super_admin and manager
        # roles holding an active tenant while abort(404)-ing the actual
        # platform owner. A single tenant manager could therefore rewrite every
        # tenant's general ledger, and the owner could not reach their own tool.
        # @owner_required inverts that correctly.
        mocker.patch(
            "routes.owner.maintenance.fix_cost_centers_index_api",
            return_value={"dropped_index": True, "deleted_rows": 0},
        )
        resp = platform_owner_client.post(_FIX, data={"confirm": "FIX_COST_CENTERS"})
        assert resp.status_code == 200

    def test_non_owner_gets_404(self, no_perm_client):
        assert no_perm_client.post(_FIX, data={}).status_code == 404

    def test_company_admin_is_denied(self, auth_client, mocker):
        # The regression this pins: a tenant-scoped company admin/manager must
        # not reach a platform-wide maintenance action.
        called = mocker.patch(
            "routes.owner.maintenance.fix_cost_centers_index_api",
            return_value={"dropped_index": True, "deleted_rows": 0},
        )
        resp = auth_client.post(_FIX, data={"confirm": "FIX_COST_CENTERS"})
        assert resp.status_code == 404
        called.assert_not_called()


class TestConfirmStringContract:
    @pytest.mark.parametrize(
        ("url", "confirm"),
        [
            (_FIX, "FIX_COST_CENTERS"),
            (_GL, "REBUILD_GL_TREE"),
        ],
    )
    def test_missing_or_wrong_confirm_returns_400(self, platform_owner_client, url, confirm):
        assert platform_owner_client.post(url, data={}).status_code == 400
        resp = platform_owner_client.post(url, data={"confirm": f"{confirm}_WRONG"})
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False


class TestFixCostCenters:
    def test_success(self, platform_owner_client, mocker):
        svc = mocker.patch(
            "routes.owner.maintenance.fix_cost_centers_index_api",
            return_value={"dropped_index": True, "deleted_rows": 2},
        )
        resp = platform_owner_client.post(_FIX, data={"confirm": "FIX_COST_CENTERS"})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        svc.assert_called_once_with()

    def test_service_exception_returns_500(self, platform_owner_client, mocker):
        mocker.patch(
            "routes.owner.maintenance.fix_cost_centers_index_api",
            side_effect=RuntimeError("db offline"),
        )
        mocker.patch("routes.owner.maintenance.LoggingCore.log_error")
        resp = platform_owner_client.post(_FIX, data={"confirm": "FIX_COST_CENTERS"})
        assert resp.status_code == 500
        assert resp.get_json()["success"] is False


class TestRebuildGlTree:
    def test_with_cleanup_flag(self, platform_owner_client, mocker):
        svc = mocker.patch(
            "routes.owner.maintenance.rebuild_gl_tree_api",
            return_value={"tenants": [{"created": 3, "updated": 1}], "total_created": 3},
        )
        resp = platform_owner_client.post(_GL, data={"confirm": "REBUILD_GL_TREE", "cleanup_extra": "on"})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        svc.assert_called_once_with(cleanup_extra=True)

    def test_without_cleanup_flag(self, platform_owner_client, mocker):
        svc = mocker.patch(
            "routes.owner.maintenance.rebuild_gl_tree_api",
            return_value={"tenants": [{"created": 0, "updated": 0}], "total_created": 0},
        )
        resp = platform_owner_client.post(_GL, data={"confirm": "REBUILD_GL_TREE"})
        assert resp.status_code == 200
        svc.assert_called_once_with(cleanup_extra=False)

    def test_exception_returns_500(self, platform_owner_client, mocker):
        mocker.patch(
            "routes.owner.maintenance.rebuild_gl_tree_api",
            side_effect=Exception("rebuild failed"),
        )
        mocker.patch("routes.owner.maintenance.LoggingCore.log_error")
        resp = platform_owner_client.post(_GL, data={"confirm": "REBUILD_GL_TREE"})
        assert resp.status_code == 500
        assert resp.get_json()["success"] is False

    def test_empty_tenants(self, platform_owner_client, mocker):
        mocker.patch(
            "routes.owner.maintenance.rebuild_gl_tree_api",
            return_value={"tenants": []},
        )
        resp = platform_owner_client.post(_GL, data={"confirm": "REBUILD_GL_TREE"})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
