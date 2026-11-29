"""Auto-approval service — donation/purchase threshold gates and fallbacks."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True)
def no_real_boundary(mocker):
    """Keep batch boundaries inert in these unit tests and count them."""
    return mocker.patch(
        "services.auto_approval_service._approval_boundary",
        side_effect=lambda *_args, **_kwargs: nullcontext(),
    )


class TestApprovePendingDonations:
    """approve_pending_donations — hour threshold and audit trail."""

    @staticmethod
    def _donation(amount=100.0, hours_ago=2):
        d = MagicMock()
        d.id = 1
        d.amount_usd = amount
        d.status = "pending"
        d.created_at = datetime.now(UTC) - timedelta(hours=hours_ago)
        # A pending row is not evidence of payment: a gateway reference and a
        # settled status are both required now.
        d.gateway_transaction_id = "gw-donation-1"
        d.gateway_status = "finished"
        return d

    @staticmethod
    def _verified(mocker, status="finished"):
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value=status)
        return mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")

    def test_approves_donations_past_threshold(self, app, mocker):
        donation = self._donation()
        mock_q = MagicMock()
        mock_q.filter.return_value.all.return_value = [donation]
        mocker.patch("services.auto_approval_service.Donation.query", mock_q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        complete = self._verified(mocker)

        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_donations(hours_threshold=1)

        assert result["success"] is True
        assert result["approved_count"] == 1
        assert result["approved_amount"] == 100.0
        assert result["skipped_unverified"] == 0
        complete.assert_called_once_with(donation, source="auto_approval")

    @pytest.mark.parametrize(
        "hours_threshold,hours_ago,expected_count",
        [
            (1, 2, 1),
            (3, 2, 0),
            (24, 25, 1),
        ],
    )
    def test_threshold_limits_auto_approval(self, app, mocker, hours_threshold, hours_ago, expected_count):
        donations = [self._donation(hours_ago=hours_ago)] if hours_ago >= hours_threshold else []
        mock_q = MagicMock()
        mock_q.filter.return_value.all.return_value = donations
        mocker.patch("services.auto_approval_service.Donation.query", mock_q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        self._verified(mocker)

        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_donations(hours_threshold=hours_threshold)

        assert result["approved_count"] == expected_count

    def test_completion_failure_is_surfaced(self, app, mocker):
        """A failed completion must not be reported as an approval."""
        mock_q = MagicMock()
        mock_q.filter.return_value.all.return_value = [self._donation()]
        mocker.patch("services.auto_approval_service.Donation.query", mock_q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="finished")
        mocker.patch(
            "services.donation_gl_service.DonationGLService.complete_donation",
            side_effect=RuntimeError("db error"),
        )

        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_donations()
        assert result["success"] is False
        assert "db error" in str(result.get("error", ""))
        # Explicit per-item failure: the id and the reason are both reported,
        # and the failed row is not counted as an approval.
        assert result["failed_items"] == [{"kind": "donation", "id": 1, "error": "db error"}]
        assert result.get("approved_count", 0) == 0

    def test_unverified_donation_not_approved(self, app, mocker):
        """Elapsed time without a verified gateway payment never completes."""
        donation = self._donation()
        donation.gateway_transaction_id = None
        donation.transaction_hash = None
        donation.transaction_id = None
        donation.gateway_status = ""
        mock_q = MagicMock()
        mock_q.filter.return_value.all.return_value = [donation]
        mocker.patch("services.auto_approval_service.Donation.query", mock_q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="")
        complete = mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")

        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_donations(hours_threshold=1)
        assert result["approved_count"] == 0
        assert result["skipped_unverified"] == 1
        complete.assert_not_called()

    def test_query_failure_propagates_instead_of_silent_false(self, app, mocker, no_real_boundary):
        """A batch-level error is logged and propagated, not swallowed."""
        mock_q = MagicMock()
        mock_q.filter.side_effect = Exception("query failed")
        mocker.patch("services.auto_approval_service.Donation.query", mock_q)

        from services.auto_approval_service import AutoApprovalService

        with app.app_context(), pytest.raises(Exception, match="query failed"):
            AutoApprovalService.approve_pending_donations()
        no_real_boundary.assert_not_called()


class TestApprovePendingPurchases:
    """approve_pending_purchases — activation and linked donation override."""

    def test_approves_purchase_and_related_donation(self, app, mocker):
        purchase = MagicMock()
        purchase.id = 10
        purchase.amount_paid = 250.0
        purchase.customer_email = "buyer@test.com"
        purchase.package.slug = "gold"
        purchase.package.name_ar = "ذهبي"
        purchase.payment_status = "pending"
        purchase.created_at = datetime.now(UTC) - timedelta(hours=2)
        purchase.transaction_id = "gw-purchase-10"
        purchase.activation_date = None
        purchase.payment_details = {}
        purchase.tenant_id = 1
        purchase.package_id = 2

        related = MagicMock()
        related.status = "pending"
        related.gateway_transaction_id = "gw-purchase-10"
        related.gateway_status = "finished"

        pp_q = MagicMock()
        pp_q.filter.return_value.all.return_value = [purchase]
        don_q = MagicMock()
        don_q.filter.return_value.first.return_value = related

        mocker.patch("services.auto_approval_service.PackagePurchase.query", pp_q)
        mocker.patch("services.auto_approval_service.Donation.query", don_q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="finished")
        complete = mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")
        activate = mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package")

        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases(hours_threshold=1)

        assert result["success"] is True
        assert result["approved_count"] == 1
        assert result["skipped_unverified"] == 0
        assert purchase.activation_status == "activated"
        complete.assert_called_once_with(related, source="auto_approval_purchase")
        activate.assert_called_once()

    def test_skips_when_no_pending_purchases(self, app, mocker):
        mock_q = MagicMock()
        mock_q.filter.return_value.all.return_value = []
        mocker.patch("services.auto_approval_service.PackagePurchase.query", mock_q)

        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases()
        assert result["approved_count"] == 0


class TestRunAutoApproval:
    """run_auto_approval — orchestrates donations + purchases."""

    def test_aggregates_totals(self, mocker):
        mocker.patch(
            "services.auto_approval_service.AutoApprovalService.approve_pending_donations",
            return_value={"approved_count": 2, "approved_amount": 50.0},
        )
        mocker.patch(
            "services.auto_approval_service.AutoApprovalService.approve_pending_purchases",
            return_value={"approved_count": 1, "approved_amount": 100.0},
        )
        from services.auto_approval_service import AutoApprovalService

        result = AutoApprovalService.run_auto_approval()
        assert result["total_approved"] == 3
        assert result["total_amount"] == 150.0


class TestScheduleAutoApproval:
    def test_starts_daemon_thread(self, mocker):
        mock_thread = mocker.patch("threading.Thread")
        mock_thread.return_value.start = MagicMock()
        app = MagicMock()
        from services.auto_approval_service import schedule_auto_approval

        schedule_auto_approval(app)
        mock_thread.assert_called_once()
        assert mock_thread.call_args.kwargs.get("daemon") is True
        mock_thread.return_value.start.assert_called_once()

    def test_purchase_partial_batch_failure_is_reported(self, app, mocker, no_real_boundary):
        """One bad purchase is reported explicitly; the good one still clears."""

        def make_purchase(pid, email, amount):
            p = MagicMock()
            p.id = pid
            p.amount_paid = amount
            p.customer_email = email
            p.package.slug = "gold"
            p.package.name_ar = "Gold"
            p.payment_status = "pending"
            p.created_at = datetime.now(UTC) - timedelta(hours=2)
            p.transaction_id = f"gw-{pid}"
            p.activation_date = None
            p.payment_details = {}
            p.tenant_id = 1
            p.package_id = 2
            return p

        def make_related(pid):
            d = MagicMock()
            d.gateway_transaction_id = f"gw-{pid}"
            d.gateway_status = "finished"
            return d

        first = make_purchase(10, "a@test.com", 100.0)
        second = make_purchase(11, "b@test.com", 200.0)
        pp_q = MagicMock()
        pp_q.filter.return_value.all.return_value = [first, second]
        don_q = MagicMock()
        don_q.filter.return_value.first.side_effect = [make_related(10), make_related(11)]
        mocker.patch("services.auto_approval_service.PackagePurchase.query", pp_q)
        mocker.patch("services.auto_approval_service.Donation.query", don_q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="finished")
        mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")
        mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=[None, RuntimeError("provision down")],
        )

        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_purchases()

        assert result["success"] is False
        assert result["approved_count"] == 1
        assert first.payment_status == "completed"
        assert result["failed_items"] == [{"kind": "purchase", "id": 11, "error": "provision down"}]
        assert "purchase 11: provision down" in result["error"]
        assert no_real_boundary.call_count == 1

    def test_empty_donations_success(self, app, mocker):
        mock_q = MagicMock()
        mock_q.filter.return_value.all.return_value = []
        mocker.patch("services.auto_approval_service.Donation.query", mock_q)
        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_donations()
        assert result["approved_count"] == 0

    def test_scheduler_task_runs_once(self, app, mocker):
        mocker.patch(
            "services.auto_approval_service.AutoApprovalService.run_auto_approval",
            return_value={"total_approved": 0},
        )
        mocker.patch("time.sleep", side_effect=InterruptedError("stop"))
        captured = {}

        def fake_thread(target=None, daemon=None):
            captured["target"] = target
            return MagicMock(start=lambda: None)

        mocker.patch("threading.Thread", side_effect=fake_thread)
        from services.auto_approval_service import schedule_auto_approval

        schedule_auto_approval(app)
        with app.app_context(), pytest.raises(InterruptedError):
            captured["target"]()

    def test_scheduler_logs_errors(self, app, mocker):
        mocker.patch(
            "services.auto_approval_service.AutoApprovalService.run_auto_approval",
            side_effect=RuntimeError("boom"),
        )
        mocker.patch("time.sleep", side_effect=InterruptedError("stop"))
        captured = {}

        def fake_thread(target=None, daemon=None):
            captured["target"] = target
            return MagicMock(start=lambda: None)

        mocker.patch("threading.Thread", side_effect=fake_thread)
        from services.auto_approval_service import schedule_auto_approval

        schedule_auto_approval(app)
        with app.app_context(), pytest.raises(InterruptedError):
            captured["target"]()


class TestAutoApprovalBatchBoundaries:
    """One boundary per batch, no per-item commits, explicit failure list."""

    @staticmethod
    def _donation(pid, amount=100.0):
        d = MagicMock()
        d.id = pid
        d.amount_usd = amount
        d.status = "pending"
        d.created_at = datetime.now(UTC) - timedelta(hours=2)
        d.gateway_transaction_id = f"gw-{pid}"
        d.gateway_status = "finished"
        return d

    def test_donation_batch_uses_one_boundary(self, app, mocker, no_real_boundary):
        donations = [self._donation(1), self._donation(2)]
        q = MagicMock()
        q.filter.return_value.all.return_value = donations
        mocker.patch("services.auto_approval_service.Donation.query", q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="finished")
        complete = mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")

        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_donations()

        assert result["approved_count"] == 2
        assert result["success"] is True
        assert complete.call_count == 2
        assert no_real_boundary.call_count == 1
        # Helpers are flush-only: no explicit commit kwarg is passed.
        assert all("commit" not in call.kwargs for call in complete.call_args_list)

    def test_donation_partial_batch_failure_is_explicit(self, app, mocker, no_real_boundary):
        first, second = self._donation(1), self._donation(2, amount=250.0)
        q = MagicMock()
        q.filter.return_value.all.return_value = [first, second]
        mocker.patch("services.auto_approval_service.Donation.query", q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="finished")
        mocker.patch(
            "services.donation_gl_service.DonationGLService.complete_donation",
            side_effect=[None, RuntimeError("rate missing")],
        )

        from services.auto_approval_service import AutoApprovalService

        with app.app_context():
            result = AutoApprovalService.approve_pending_donations()

        assert result["success"] is False
        assert result["approved_count"] == 1
        assert result["failed_items"] == [{"kind": "donation", "id": 2, "error": "rate missing"}]
        assert "donation 2: rate missing" in result["error"]
        assert no_real_boundary.call_count == 1

    def test_batch_commit_failure_propagates(self, app, mocker):
        """If the single boundary fails, no partial success result is returned."""

        @contextmanager
        def failing_commit(*_args, **_kwargs):
            yield
            raise RuntimeError("commit boom")

        q = MagicMock()
        q.filter.return_value.all.return_value = [self._donation(1)]
        mocker.patch("services.auto_approval_service.Donation.query", q)
        mocker.patch("services.auto_approval_service.LoggingCore.log_audit")
        mocker.patch("services.auto_approval_service.requery_gateway_status", return_value="finished")
        mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")
        mocker.patch(
            "services.auto_approval_service._approval_boundary",
            side_effect=failing_commit,
        )

        from services.auto_approval_service import AutoApprovalService

        with app.app_context(), pytest.raises(RuntimeError, match="commit boom"):
            AutoApprovalService.approve_pending_donations()
