"""Wave 4D — the maintenance notification's durable record vs. its delivery.

``transition_status`` and ``record_customer_approval`` used to wrap the whole
notification call in a ``try/except → logger.debug``. That discarded the only
durable evidence (the audit row) whenever delivery failed. The record is now
written first, outside the best-effort guard, and only delivery is allowed to
fail. These tests pin both halves of that contract.
"""

from __future__ import annotations

import pytest

from models import AuditLog, MaintenanceOrderStatus
from services.maintenance_order_service import (
    _NOTIFICATION_OUTBOX_ACTION,
    MaintenanceService,
)


def _make_order(db_session, tenant, user, warehouse, *, serial="W4D-NOTIFICATION-1"):
    return MaintenanceService.create_order(
        tenant_id=tenant.id,
        branch_id=warehouse.branch_id,
        warehouse_id=warehouse.id,
        customer_id=None,
        customer_name="Notification Customer",
        customer_phone=None,
        device_brand=None,
        device_model=None,
        device_serial_number=serial,
        device_imei=None,
        device_plate=None,
        device_km=None,
        device_fault_description=None,
        received_by=user.id,
    )


def _awaiting_approved_quote(db_session, tenant, user, warehouse):
    """An order in WAITING_APPROVAL whose customer signature is recorded."""
    order = _make_order(db_session, tenant, user, warehouse)
    for status in (MaintenanceOrderStatus.DIAGNOSIS, MaintenanceOrderStatus.WAITING_APPROVAL):
        MaintenanceService.transition_status(order.id, tenant.id, to_status=status, changed_by=user.id)
    order.customer_signature = True
    db_session.flush()
    return order


def _outbox_rows(db_session, order_id):
    return (
        db_session.query(AuditLog)
        .filter(
            AuditLog.action == _NOTIFICATION_OUTBOX_ACTION,
            AuditLog.table_name == "notifications",
            AuditLog.record_id == order_id,
        )
        .all()
    )


class TestDurableRecordSurvivesDeliveryFailure:
    def test_transition_keeps_the_audit_row_when_delivery_raises(
        self, mocker, db_session, sample_tenant, sample_user, sample_warehouse
    ):
        order = _awaiting_approved_quote(db_session, sample_tenant, sample_user, sample_warehouse)
        deliver = mocker.patch(
            "services.notification_service.NotificationService.send_notification",
            side_effect=RuntimeError("notification channel unreachable"),
        )
        warning = mocker.patch("services.maintenance_order_service.logger.warning")

        released = MaintenanceService.transition_status(
            order.id,
            sample_tenant.id,
            to_status=MaintenanceOrderStatus.IN_PROGRESS,
            changed_by=sample_user.id,
        )

        assert released.status == MaintenanceOrderStatus.IN_PROGRESS
        deliver.assert_called_once()
        warning.assert_called_once()
        assert warning.call_args.kwargs.get("exc_info") is True
        rows = _outbox_rows(db_session, order.id)
        assert len(rows) == 1
        assert rows[0].changes["data"]["tenant_id"] == sample_tenant.id
        assert rows[0].changes["data"]["status"] == MaintenanceOrderStatus.IN_PROGRESS

    def test_customer_approval_keeps_the_audit_row_when_delivery_raises(
        self, mocker, db_session, sample_tenant, sample_user, sample_warehouse
    ):
        order = _make_order(db_session, sample_tenant, sample_user, sample_warehouse)
        deliver = mocker.patch(
            "services.notification_service.NotificationService.send_notification",
            side_effect=RuntimeError("notification channel unreachable"),
        )
        warning = mocker.patch("services.maintenance_order_service.logger.warning")

        approved = MaintenanceService.record_customer_approval(order.id, sample_tenant.id, recorded_by=sample_user.id)

        assert approved.customer_signature is True
        deliver.assert_called_once()
        assert warning.call_args.kwargs.get("exc_info") is True
        rows = _outbox_rows(db_session, order.id)
        assert len(rows) == 1
        assert rows[0].changes["data"]["tenant_id"] == sample_tenant.id


class TestFailedDurableWriteAbortsTheOperation:
    def test_transition_does_not_report_success_when_the_audit_write_fails(
        self, mocker, db_session, sample_tenant, sample_user, sample_warehouse
    ):
        order = _awaiting_approved_quote(db_session, sample_tenant, sample_user, sample_warehouse)
        mocker.patch(
            "services.logging_core.LoggingCore.log_audit",
            side_effect=RuntimeError("audit_logs unavailable"),
        )
        deliver = mocker.patch("services.notification_service.NotificationService.send_notification")
        success_log = mocker.patch("services.maintenance_order_service.log_financial")

        with pytest.raises(RuntimeError, match="audit_logs unavailable"):
            MaintenanceService.transition_status(
                order.id,
                sample_tenant.id,
                to_status=MaintenanceOrderStatus.IN_PROGRESS,
                changed_by=sample_user.id,
            )

        # No delivery was attempted and the transition never reached its
        # completion log, so the caller cannot mistake this for success.
        deliver.assert_not_called()
        success_log.assert_not_called()
        assert _outbox_rows(db_session, order.id) == []

    def test_customer_approval_does_not_report_success_when_the_audit_write_fails(
        self, mocker, db_session, sample_tenant, sample_user, sample_warehouse
    ):
        order = _make_order(db_session, sample_tenant, sample_user, sample_warehouse)
        mocker.patch(
            "services.logging_core.LoggingCore.log_audit",
            side_effect=RuntimeError("audit_logs unavailable"),
        )
        deliver = mocker.patch("services.notification_service.NotificationService.send_notification")

        with pytest.raises(RuntimeError, match="audit_logs unavailable"):
            MaintenanceService.record_customer_approval(order.id, sample_tenant.id, recorded_by=sample_user.id)

        # The caller sees the failure instead of an approval that merely
        # looked written: nothing was delivered and no outbox row exists.
        deliver.assert_not_called()
        assert _outbox_rows(db_session, order.id) == []


class TestDurableRecordAndDeliveryBothHappenOnSuccess:
    def test_transition_records_once_and_delivers_once(
        self, mocker, db_session, sample_tenant, sample_user, sample_warehouse
    ):
        order = _awaiting_approved_quote(db_session, sample_tenant, sample_user, sample_warehouse)
        deliver = mocker.patch("services.notification_service.NotificationService.send_notification")

        MaintenanceService.transition_status(
            order.id,
            sample_tenant.id,
            to_status=MaintenanceOrderStatus.IN_PROGRESS,
            changed_by=sample_user.id,
        )

        assert len(_outbox_rows(db_session, order.id)) == 1
        deliver.assert_called_once()
        kwargs = deliver.call_args.kwargs
        assert kwargs["notification_type"] == "success"
        assert kwargs["data"]["order_id"] == order.id

    def test_customer_approval_records_once_and_delivers_once(
        self, mocker, db_session, sample_tenant, sample_user, sample_warehouse
    ):
        order = _make_order(db_session, sample_tenant, sample_user, sample_warehouse)
        deliver = mocker.patch("services.notification_service.NotificationService.send_notification")

        MaintenanceService.record_customer_approval(order.id, sample_tenant.id, recorded_by=sample_user.id)

        assert len(_outbox_rows(db_session, order.id)) == 1
        deliver.assert_called_once()
        assert deliver.call_args.kwargs["data"]["order_id"] == order.id
