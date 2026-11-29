"""Coverage boost for services/auto_approval_service.py.

Real branch tests for the gateway-evidence helpers, the per-item failure
reporting, the purchase verification/duration fallbacks, and the scheduler's
duplicate/stop-event guards. Everything is patched at the service boundary; no
production code is changed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.auto_approval_service import (
    VERIFIED_GATEWAY_STATUSES,
    AutoApprovalService,
    _failure_entries,
    _gateway_reference,
    apply_gateway_status,
    has_verified_gateway_payment,
    requery_gateway_status,
    schedule_auto_approval,
)

# ── Gateway evidence helpers ──────────────────────────────────────────────


class TestGatewayReference:
    def test_reference_precedence_and_fallbacks(self):
        rec = SimpleNamespace(
            gateway_transaction_id="  gw-1  ",
            transaction_hash="hash-1",
            transaction_id="client-1",
        )
        assert _gateway_reference(rec) == "gw-1"
        rec.gateway_transaction_id = "  "
        assert _gateway_reference(rec) == "hash-1"
        rec.transaction_hash = None
        assert _gateway_reference(rec) == "client-1"
        rec.transaction_id = None
        assert _gateway_reference(rec) == ""

    def test_missing_attributes_are_tolerated(self):
        assert _gateway_reference(SimpleNamespace()) == ""


class TestHasVerifiedGatewayPayment:
    @pytest.mark.parametrize("status", sorted(VERIFIED_GATEWAY_STATUSES))
    def test_every_settled_status_is_accepted(self, status):
        rec = SimpleNamespace(gateway_transaction_id="gw-1", gateway_status=status)
        assert has_verified_gateway_payment(rec) is True

    def test_explicit_status_argument_overrides_record(self):
        rec = SimpleNamespace(gateway_transaction_id="gw-1", gateway_status="pending")
        assert has_verified_gateway_payment(rec) is False
        assert has_verified_gateway_payment(rec, status="captured") is True

    def test_reference_is_required(self):
        rec = SimpleNamespace(gateway_transaction_id=None, gateway_status="finished")
        assert has_verified_gateway_payment(rec) is False

    def test_status_is_normalized_with_strip_and_lower(self):
        rec = SimpleNamespace(transaction_hash="h", gateway_status="  FINISHED ")
        assert has_verified_gateway_payment(rec) is True

    def test_unknown_status_is_rejected(self):
        rec = SimpleNamespace(gateway_transaction_id="gw-1", gateway_status="pending")
        assert has_verified_gateway_payment(rec) is False


class TestRequeryGatewayStatus:
    def test_no_reference_short_circuits(self, mocker):
        gw = mocker.patch("services.nowpayments_service.NOWPaymentsService")
        assert requery_gateway_status(SimpleNamespace()) == ""
        gw.assert_not_called()

    def test_gateway_exception_fails_closed(self, mocker):
        mocker.patch(
            "services.nowpayments_service.NOWPaymentsService",
            return_value=SimpleNamespace(get_payment_status=MagicMock(side_effect=RuntimeError("down"))),
        )
        rec = SimpleNamespace(gateway_transaction_id="gw-1")
        assert requery_gateway_status(rec) == ""

    def test_unsuccessful_result_returns_empty(self, mocker):
        mocker.patch(
            "services.nowpayments_service.NOWPaymentsService",
            return_value=SimpleNamespace(get_payment_status=MagicMock(return_value={"success": False})),
        )
        rec = SimpleNamespace(gateway_transaction_id="gw-1")
        assert requery_gateway_status(rec) == ""

    @pytest.mark.parametrize(
        "payload,expected",
        [
            ({"payment_status": "finished"}, "completed"),
            ({"status": "paid"}, "completed"),
            ({"payment_status": "", "status": "confirmed"}, "completed"),
            ({}, ""),
        ],
    )
    def test_payment_status_then_status_fallback(self, mocker, payload, expected):
        mocker.patch(
            "services.nowpayments_service.NOWPaymentsService",
            return_value=SimpleNamespace(get_payment_status=MagicMock(return_value={"success": True, "data": payload})),
        )
        rec = SimpleNamespace(gateway_transaction_id="gw-1")
        assert requery_gateway_status(rec) == expected

    def test_none_result_is_tolerated(self, mocker):
        mocker.patch(
            "services.nowpayments_service.NOWPaymentsService",
            return_value=SimpleNamespace(get_payment_status=MagicMock(return_value=None)),
        )
        assert requery_gateway_status(SimpleNamespace(transaction_id="t")) == ""


class TestApplyGatewayStatus:
    def test_stamps_only_when_changed(self):
        rec = SimpleNamespace(gateway_status="pending")
        assert apply_gateway_status(rec, " finished ") == "completed"
        assert rec.gateway_status == "completed"
        # A second, identical application leaves the value untouched.
        assert apply_gateway_status(rec, "finished") == "completed"
        assert rec.gateway_status == "completed"


class TestFailureEntries:
    def test_backward_compatible_error_field(self):
        entries = _failure_entries(
            [
                {"kind": "donation", "id": 1, "error": "boom"},
                {"kind": "purchase", "id": 2, "error": "bang"},
            ]
        )
        assert entries == {"error": "donation 1: boom; purchase 2: bang"}


# ── Batch approvals ───────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def no_real_boundary(mocker):
    """Keep the batch boundary inert; helpers are patched at the boundary."""
    return mocker.patch(
        "services.auto_approval_service._approval_boundary",
        side_effect=lambda *_a, **_kw: __import__("contextlib").nullcontext(),
    )


def _donation(pid=1, *, status="pending", reference="gw-1", gateway_status="finished", hours_ago=2):
    return SimpleNamespace(
        id=pid,
        amount_usd=100.0,
        status=status,
        created_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        gateway_transaction_id=reference,
        transaction_hash=None,
        transaction_id=None,
        gateway_status=gateway_status,
    )


class TestDonationBatchBranches:
    def test_live_status_is_stamped_before_completion(self, app, mocker):
        donation = _donation(gateway_status="pending")
        q = MagicMock()
        q.filter.return_value.all.return_value = [donation]
        mocker.patch("services.auto_approval_service.Donation.query", q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="finished")
        complete = mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")

        with app.app_context():
            result = AutoApprovalService.approve_pending_donations()

        assert result["approved_count"] == 1
        assert donation.gateway_status == "completed"
        complete.assert_called_once_with(donation, source="auto_approval")

    def test_multiple_failures_accumulate_in_error_field(self, app, mocker):
        first, second = _donation(1), _donation(2)
        q = MagicMock()
        q.filter.return_value.all.return_value = [first, second]
        mocker.patch("services.auto_approval_service.Donation.query", q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="")
        mocker.patch(
            "services.donation_gl_service.DonationGLService.complete_donation",
            side_effect=[RuntimeError("first boom"), RuntimeError("second boom")],
        )

        with app.app_context():
            result = AutoApprovalService.approve_pending_donations()

        assert result["success"] is False
        assert result["approved_count"] == 0
        assert [item["error"] for item in result["failed_items"]] == ["first boom", "second boom"]
        assert result["error"] == "donation 1: first boom; donation 2: second boom"


def _purchase(pid=10, *, reference="gw-p-10", hours_ago=2, tenant_id=1, package_id=2, details=None):
    package = SimpleNamespace(slug="pro", name_ar="Pro")
    return SimpleNamespace(
        id=pid,
        amount_paid=250.0,
        customer_email="buyer@test.com",
        package=package,
        payment_status="pending",
        created_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        transaction_id=reference,
        activation_date=None,
        activation_status=None,
        payment_details={} if details is None else details,
        tenant_id=tenant_id,
        package_id=package_id,
        duration_type=None,
    )


def _linked_donation(reference="gw-p-10", *, gateway_status="finished", gateway_transaction_id=None):
    return SimpleNamespace(
        gateway_transaction_id=reference if gateway_transaction_id is None else gateway_transaction_id,
        transaction_hash="hash-10",
        gateway_status=gateway_status,
        payment_method="card",
    )


def _patch_purchase_batch(mocker, purchases, donations, *, live_status="finished"):
    pp_q = MagicMock()
    pp_q.filter.return_value.all.return_value = purchases
    don_q = MagicMock()
    don_q.filter.return_value.first.side_effect = donations
    mocker.patch("services.auto_approval_service.PackagePurchase.query", pp_q)
    mocker.patch("services.auto_approval_service.Donation.query", don_q)
    mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
    mocker.patch("services.auto_approval_service.requery_gateway_status", return_value=live_status)
    complete = mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")
    activate = mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package")
    return complete, activate


class TestPurchaseBatchBranches:
    def test_no_related_donation_is_skipped(self, app, mocker):
        complete, activate = _patch_purchase_batch(mocker, [_purchase()], [None])
        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases()
        assert result["approved_count"] == 0
        assert result["skipped_unverified"] == 1
        complete.assert_not_called()
        activate.assert_not_called()

    def test_reference_mismatch_is_skipped(self, app, mocker):
        purchase = _purchase(reference="gw-p-10")
        complete, activate = _patch_purchase_batch(
            mocker, [purchase], [_linked_donation(gateway_transaction_id="different")]
        )
        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases()
        assert result["skipped_unverified"] == 1
        assert purchase.payment_status == "pending"
        complete.assert_not_called()
        activate.assert_not_called()

    def test_donation_hash_fallback_matches_purchase_reference(self, app, mocker):
        purchase = _purchase(reference="hash-10")
        linked = _linked_donation(gateway_transaction_id="", gateway_status="finished")
        linked.gateway_transaction_id = ""
        complete, activate = _patch_purchase_batch(mocker, [purchase], [linked])
        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases()
        assert result["approved_count"] == 1
        complete.assert_called_once()

    def test_live_status_is_written_to_payment_details(self, app, mocker):
        purchase = _purchase()
        linked = _linked_donation(gateway_status="pending")
        complete, activate = _patch_purchase_batch(mocker, [purchase], [linked], live_status="paid")
        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases()
        assert result["approved_count"] == 1
        # The purchase carries the raw gateway status; the donation carries the
        # normalised one from apply_gateway_status.
        assert purchase.payment_details["gateway_status"] == "paid"
        assert linked.gateway_status == "completed"
        activate.assert_called_once()

    def test_duration_type_falls_back_to_attribute_then_default(self, app, mocker):
        purchase = _purchase(details={})
        purchase.duration_type = "annual"
        _complete, activate = _patch_purchase_batch(mocker, [purchase], [_linked_donation()])
        with app.app_context():
            AutoApprovalService.approve_pending_purchases()
        assert activate.call_args.kwargs["duration_type"] == "annual"

        purchase2 = _purchase(pid=11, details={})
        _complete2, activate2 = _patch_purchase_batch(mocker, [purchase2], [_linked_donation()])
        with app.app_context():
            AutoApprovalService.approve_pending_purchases()
        assert activate2.call_args.kwargs["duration_type"] == "monthly"

    def test_purchase_without_tenant_or_package_skips_provisioning(self, app, mocker):
        purchase = _purchase(tenant_id=None, package_id=None)
        complete, activate = _patch_purchase_batch(mocker, [purchase], [_linked_donation()])
        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases()
        assert result["approved_count"] == 1
        activate.assert_not_called()
        complete.assert_called_once()


# ── Scheduler guards ──────────────────────────────────────────────────────


class TestSchedulerGuards:
    def test_skip_if_scheduled_reuses_existing_handle(self, mocker):
        app = MagicMock()
        from services import auto_approval_service as mod

        existing = {"thread": MagicMock(), "stop_event": MagicMock()}
        mod._auto_approval_schedulers[app] = existing
        thread = mocker.patch("threading.Thread")
        try:
            assert schedule_auto_approval(app, skip_if_scheduled=True) is existing
            thread.assert_not_called()
        finally:
            mod._auto_approval_schedulers.pop(app, None)

    def test_provided_stop_event_is_reused(self, mocker):
        app = MagicMock()
        from services import auto_approval_service as mod

        stop_event = MagicMock()
        handle = schedule_auto_approval(app, stop_event)
        try:
            assert handle["stop_event"] is stop_event
        finally:
            mod._auto_approval_schedulers.pop(app, None)

    def test_duplicate_without_flag_still_starts_a_thread(self, mocker):
        app = MagicMock()
        from services import auto_approval_service as mod

        existing = {"thread": MagicMock(), "stop_event": MagicMock()}
        mod._auto_approval_schedulers[app] = existing
        thread = mocker.patch("threading.Thread")
        try:
            handle = schedule_auto_approval(app)
            assert handle is not existing
            thread.assert_called_once()
        finally:
            mod._auto_approval_schedulers.pop(app, None)


class TestRemainingBatchAndSchedulerBranches:
    def test_purchase_without_live_status_is_still_verified_from_stored_evidence(self, app, mocker):
        purchase = _purchase()
        linked = _linked_donation(gateway_status="completed")
        pp_q = MagicMock()
        pp_q.filter.return_value.all.return_value = [purchase]
        don_q = MagicMock()
        don_q.filter.return_value.first.return_value = linked
        mocker.patch("services.auto_approval_service.PackagePurchase.query", pp_q)
        mocker.patch("services.auto_approval_service.Donation.query", don_q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        # Gateway unreachable: no fresh status is stamped, but the signed
        # status already on the donation is still valid evidence.
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="")
        mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")
        mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package")

        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases()

        assert result["approved_count"] == 1
        assert "gateway_status" not in purchase.payment_details

    def test_existing_activation_date_is_left_untouched(self, app, mocker):
        purchase = _purchase()
        from datetime import datetime as dt

        stamp = dt(2020, 1, 1, tzinfo=UTC)
        purchase.activation_date = stamp
        _complete, _activate = _patch_purchase_batch(mocker, [purchase], [_linked_donation()])
        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases()
        assert result["approved_count"] == 1
        assert purchase.activation_date == stamp

    @staticmethod
    def _run_scheduler_task(mocker, *, fail=False, stop_after_first=False):
        import threading

        app = MagicMock()
        mod = __import__("services.auto_approval_service", fromlist=["schedule_auto_approval"])
        stop_event = threading.Event()

        def fake_sleep(seconds):
            # The initial 60s startup delay must not stop the loop; the hourly
            # wait after the first run does.
            if seconds == 3600:
                stop_event.set()
            return None

        mocker.patch("time.sleep", side_effect=fake_sleep)
        run = mocker.patch.object(
            AutoApprovalService,
            "run_auto_approval",
            side_effect=RuntimeError("batch boom") if fail else {"total_approved": 0},
        )
        captured = {}

        def fake_thread(target=None, daemon=None):
            captured["target"] = target
            return MagicMock(start=lambda: None)

        mocker.patch("threading.Thread", side_effect=fake_thread)
        mod.schedule_auto_approval(app, stop_event)
        try:
            captured["target"]()
        finally:
            mod._auto_approval_schedulers.pop(app, None)
        return run

    def test_scheduler_logs_batch_exception_and_stops(self, mocker):
        run = self._run_scheduler_task(mocker, fail=True)
        run.assert_called_once()

    def test_scheduler_loops_until_stop_event_is_set(self, mocker):
        run = self._run_scheduler_task(mocker, stop_after_first=True)
        run.assert_called_once()
