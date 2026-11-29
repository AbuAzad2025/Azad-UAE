"""Wave 3H — the owner activation route owns one flush-only boundary.

The owner guard stays in place. Provisioning is called with ``commit=False``
and the audit/feedback happen only after the single commit; on failure the
whole activation rolls back.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from extensions import db
from services.saas_provisioning_service import SaaSProvisioningError
from utils.db_safety import atomic_transaction as real_atomic_transaction


@pytest.fixture
def oa_client(app_factory, bypass_owner_auth):
    from routes.owner_admin import owner_admin_bp

    app = app_factory(owner_admin_bp)
    return app.test_client()


@pytest.fixture
def session_spy(mocker):
    session = MagicMock(name="w3h-owner-session")
    mocker.patch.object(db, "session", session)
    return session


@pytest.fixture
def boundary_spy(mocker):
    events: list[tuple[str, str]] = []

    @contextmanager
    def spy(description):
        events.append(("enter", description))
        with real_atomic_transaction(description):
            try:
                yield
            except Exception:
                events.append(("rollback", description))
                raise
            else:
                events.append(("commit", description))

    mocker.patch("routes.owner_admin.atomic_transaction", spy)
    return events


def _stub_entities(mocker, tenant_id=11, package_id=12):
    tenant = MagicMock(name="tenant")
    tenant.id = tenant_id
    tenant.name = "W3H Tenant"
    tenant.name_ar = "مستأجر"
    package = MagicMock(name="package")
    package.id = package_id
    package.slug = "w3h"
    package.name_en = "W3H Package"
    mocker.patch("services.owner_ops_service.OwnerOpsService.get_tenant", return_value=tenant)
    mocker.patch("services.owner_ops_service.OwnerOpsService.get_package", return_value=package)
    return tenant, package


def _form(tenant_id=11, package_id=12, duration="monthly"):
    return {
        "tenant_id": tenant_id,
        "package_id": package_id,
        "duration_type": duration,
    }


class TestOwnerActivationBoundary:
    def test_one_commit_flush_only_service_and_post_commit_audit(self, oa_client, mocker, session_spy, boundary_spy):
        _stub_entities(mocker)
        order: list[str] = []
        provision = mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=lambda **_kwargs: order.append("provision") or {"tenant_id": 11},
        )

        def audit(*_args, **_kwargs):
            assert session_spy.commit.call_count == 1
            order.append("audit")

        mocker.patch("routes.owner_admin.logger.info", side_effect=audit)

        resp = oa_client.post("/super-admin/activate-subscription", data=_form())

        assert resp.status_code == 302
        assert boundary_spy == [
            ("enter", "owner_admin_activate_subscription"),
            ("commit", "owner_admin_activate_subscription"),
        ]
        assert session_spy.commit.call_count == 1
        assert session_spy.rollback.call_count == 0
        assert provision.call_args.kwargs["commit"] is False
        assert order == ["provision", "audit"]

    def test_owner_guard_still_applies(self, client, app, mocker):
        # No bypass_owner_auth fixture here: an anonymous caller cannot reach
        # the boundary at all.
        boundary = mocker.patch("routes.owner_admin.atomic_transaction")
        resp = client.post("/super-admin/activate-subscription", data=_form())
        assert resp.status_code == 404
        boundary.assert_not_called()

    def test_failure_rolls_back_and_does_not_emit_audit(self, oa_client, mocker, session_spy, boundary_spy):
        _stub_entities(mocker)
        mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=SaaSProvisioningError("inactive package"),
        )
        audit = mocker.patch("routes.owner_admin.logger.info")

        resp = oa_client.post("/super-admin/activate-subscription", data=_form())

        assert resp.status_code == 302
        assert boundary_spy == [
            ("enter", "owner_admin_activate_subscription"),
            ("rollback", "owner_admin_activate_subscription"),
        ]
        assert session_spy.rollback.call_count == 1
        assert session_spy.commit.call_count == 0
        audit.assert_not_called()
        with oa_client.session_transaction() as sess:
            assert any(category == "danger" for category, _ in sess.get("_flashes", []))

    def test_flush_only_write_survives_request_completion(self, oa_client, db_session, mocker):
        from decimal import Decimal

        from models import Tenant
        from models.package import Package

        unique = uuid.uuid4().hex[:8]
        tenant = Tenant(
            name=f"W3H Owner {unique}",
            name_ar="و3 اتش مالك",
            slug=f"w3h-owner-{unique}",
            email=f"w3h-owner-{unique}@example.com",
            phone_1="0500000000",
            country="AE",
            subscription_plan="before-w3h",
            default_currency="AED",
        )
        package = Package(
            name_ar="باقة",
            name_en=f"W3H Pkg {unique}",
            slug=f"w3h-pkg-{unique}",
            price=Decimal("10.000"),
            is_active=True,
        )
        db_session.add_all([tenant, package])
        db_session.commit()
        tenant_id = tenant.id
        expected = f"after-w3h-{unique}"

        mocker.patch("services.owner_ops_service.OwnerOpsService.get_tenant", return_value=tenant)
        mocker.patch("services.owner_ops_service.OwnerOpsService.get_package", return_value=package)

        def flush_only_provision(**_kwargs):
            row = db.session.get(Tenant, tenant_id)
            row.subscription_plan = expected
            db.session.flush()  # the route, not the service, owns the commit
            return {"tenant_id": tenant_id}

        try:
            mocker.patch(
                "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
                side_effect=flush_only_provision,
            )
            resp = oa_client.post(
                "/super-admin/activate-subscription",
                data=_form(tenant_id=tenant_id, package_id=package.id),
            )
            assert resp.status_code == 302

            with db.engine.connect() as conn:
                stored = conn.execute(
                    text("SELECT subscription_plan FROM tenants WHERE id = :tid"),
                    {"tid": tenant_id},
                ).scalar()
            assert stored == expected
        finally:
            tenant.subscription_plan = "before-w3h"
            db_session.commit()
            db_session.delete(package)
            db_session.delete(tenant)
            db_session.commit()
