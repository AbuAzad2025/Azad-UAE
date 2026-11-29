"""Coverage for the uncovered HTTP branches of ``routes/maintenance.py``.

The module's other route tests exercise the happy paths against a real
database. These tests target the remaining arms through the Flask test
client with the service boundary mocked: the cancel / assign / approve /
archive / device-correction routes, their ``ValueError`` arms, the status
route's money-action guard and its ``ValueError`` arm, and the warranty
feature-gated paths. Auth, tenant resolution and the transaction boundary
are patched so no database is needed; the route handlers themselves are real.
"""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from models import MaintenanceOrderStatus


@pytest.fixture
def m2_client(app_factory, bypass_permission_auth):
    from routes.maintenance import maintenance_bp

    return app_factory(maintenance_bp).test_client()


@pytest.fixture
def m2_order():
    order = MagicMock()
    order.id = 17
    order.status = MaintenanceOrderStatus.RECEIVED
    return order


@pytest.fixture
def m2_env(m2_client, m2_order):
    """Patch the database-touching helpers; yield (client, order)."""
    tenant = MagicMock()
    tenant.enable_maintenance = True
    tenant.enable_warranty_tracking = True
    with ExitStack() as stack:
        stack.enter_context(patch("routes.maintenance.atomic_transaction"))
        stack.enter_context(patch("routes.maintenance._order_or_404", return_value=m2_order))
        # require_subscription_feature resolves the tenant directly from db.session.
        stack.enter_context(patch("extensions.db.session.get", return_value=tenant))
        yield m2_client, m2_order


class TestCancelOrder:
    def test_cancel_sets_the_two_money_flags(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.transition_status") as transition:
            resp = client.post(
                f"/maintenance/{order.id}/cancel",
                data={"note": "refund the deposit"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        transition.assert_called_once()
        kwargs = transition.call_args.kwargs
        assert kwargs["order_id"] == order.id
        assert kwargs["tenant_id"] == 1
        assert kwargs["changed_by"] == 42
        assert kwargs["to_status"] == MaintenanceOrderStatus.CANCELLED
        assert kwargs["allow_cancel"] is True
        assert kwargs["settle_deposit"] is True
        assert kwargs["note"] == "refund the deposit"

    def test_cancel_defaults_the_note(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.transition_status") as transition:
            resp = client.post(f"/maintenance/{order.id}/cancel", data={}, follow_redirects=False)
        assert resp.status_code == 302
        assert transition.call_args.kwargs["note"]

    def test_cancel_value_error_is_flashed(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.transition_status", side_effect=ValueError("locked")):
            resp = client.post(f"/maintenance/{order.id}/cancel", data={}, follow_redirects=False)
        assert resp.status_code == 302
        assert "/maintenance/" in resp.headers["Location"]


class TestAssignTechnicians:
    def test_assign_success(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.assign_technicians") as assign:
            resp = client.post(
                f"/maintenance/{order.id}/assign",
                data={"engineer_id": "7", "service_advisor_id": "9"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        assign.assert_called_once_with(
            order_id=order.id,
            tenant_id=1,
            engineer_id="7",
            service_advisor_id="9",
            assigned_by=42,
        )

    def test_assign_blank_ids_become_none(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.assign_technicians") as assign:
            resp = client.post(f"/maintenance/{order.id}/assign", data={}, follow_redirects=False)
        assert resp.status_code == 302
        assert assign.call_args.kwargs["engineer_id"] is None
        assert assign.call_args.kwargs["service_advisor_id"] is None

    def test_assign_value_error_is_flashed(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.assign_technicians", side_effect=ValueError("busy")):
            resp = client.post(f"/maintenance/{order.id}/assign", data={}, follow_redirects=False)
        assert resp.status_code == 302


class TestRecordApproval:
    def test_approval_success(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.record_customer_approval") as approve:
            resp = client.post(
                f"/maintenance/{order.id}/approve",
                data={"note": "accepted by phone"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        approve.assert_called_once_with(
            order_id=order.id,
            tenant_id=1,
            recorded_by=42,
            note="accepted by phone",
        )

    def test_approval_value_error_is_flashed(self, m2_env):
        client, order = m2_env
        with patch(
            "routes.maintenance.MaintenanceService.record_customer_approval",
            side_effect=ValueError("already approved"),
        ):
            resp = client.post(f"/maintenance/{order.id}/approve", data={}, follow_redirects=False)
        assert resp.status_code == 302


class TestArchiveEntity:
    def test_archive_success(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.archive_entity") as archive:
            resp = client.post(
                f"/maintenance/{order.id}/archive",
                data={"kind": "line", "entity_id": "5", "note": "duplicate"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        archive.assert_called_once_with(
            order_id=order.id,
            tenant_id=1,
            kind="line",
            entity_id=5,
            archived_by=42,
            note="duplicate",
        )

    def test_archive_non_numeric_entity_id_is_refused(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.archive_entity") as archive:
            resp = client.post(
                f"/maintenance/{order.id}/archive",
                data={"kind": "line", "entity_id": "not-an-int"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        archive.assert_not_called()

    def test_archive_value_error_is_flashed(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.archive_entity", side_effect=ValueError("linked")):
            resp = client.post(
                f"/maintenance/{order.id}/archive",
                data={"kind": "receipt", "entity_id": "5"},
                follow_redirects=False,
            )
        assert resp.status_code == 302


class TestCorrectDevice:
    def test_device_correction_success(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.WarrantyService.correct_device_identifiers") as correct:
            resp = client.post(
                f"/maintenance/{order.id}/warranty/device-correct",
                data={
                    "device_id": "3",
                    "reason": "ambiguous match",
                    "serial_number": "SN-1",
                    "imei": "123456789012345",
                    "plate": "A12345",
                },
                follow_redirects=False,
            )
        assert resp.status_code == 302
        correct.assert_called_once_with(
            1,
            device_id=3,
            performed_by=42,
            reason="ambiguous match",
            serial_number="SN-1",
            imei="123456789012345",
            plate="A12345",
        )

    def test_device_correction_blank_identifiers_become_none(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.WarrantyService.correct_device_identifiers") as correct:
            resp = client.post(f"/maintenance/{order.id}/warranty/device-correct", data={}, follow_redirects=False)
        assert resp.status_code == 302
        assert correct.call_args.kwargs["device_id"] == 0
        for field in ("serial_number", "imei", "plate", "reason"):
            assert correct.call_args.kwargs[field] is None

    def test_device_correction_non_numeric_id_is_refused(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.WarrantyService.correct_device_identifiers") as correct:
            resp = client.post(
                f"/maintenance/{order.id}/warranty/device-correct",
                data={"device_id": "oops"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        correct.assert_not_called()

    def test_device_correction_value_error_is_flashed(self, m2_env):
        client, order = m2_env
        with patch(
            "routes.maintenance.WarrantyService.correct_device_identifiers",
            side_effect=ValueError("no such device"),
        ):
            resp = client.post(
                f"/maintenance/{order.id}/warranty/device-correct",
                data={"device_id": "3"},
                follow_redirects=False,
            )
        assert resp.status_code == 302


class TestReturnQuantityGuard:
    def test_negative_return_quantity_is_refused_at_the_boundary(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.create_return") as create_return:
            resp = client.post(
                f"/maintenance/{order.id}/returns",
                data={"return_qty_1": "-1", "reason": "oops"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        create_return.assert_not_called()


class TestStatusGuardAndValueError:
    def test_closed_status_cannot_be_set_from_the_status_screen(self, m2_env):
        client, order = m2_env
        for forbidden in (MaintenanceOrderStatus.CLOSED, MaintenanceOrderStatus.CANCELLED):
            with patch("routes.maintenance.MaintenanceService.transition_status") as transition:
                resp = client.post(
                    f"/maintenance/{order.id}/status",
                    data={"status": forbidden},
                    follow_redirects=False,
                )
            assert resp.status_code == 302
            transition.assert_not_called()

    def test_status_value_error_is_flashed(self, m2_env):
        client, order = m2_env
        with patch("routes.maintenance.MaintenanceService.transition_status", side_effect=ValueError("illegal")):
            resp = client.post(
                f"/maintenance/{order.id}/status",
                data={"status": "in_progress", "note": "started"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
