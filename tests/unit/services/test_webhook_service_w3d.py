"""Wave 3D — webhook transaction boundaries and signed-status replay.

The four defects pinned here are:

* T-10: a purchase webhook used to commit twice (provisioning, then a trailing
  boundary), so a partial failure could strand a provisioned tenant.
* T-F05: the signed gateway status was stamped before an early return that sat
  outside any boundary, so a replay could leave a stale stored status.
* T-06/F-06: a broad catch returned ``success: False`` without clearing an
  aborted session, which turned the *next* request into PendingRollbackError.
"""

from __future__ import annotations

import uuid
from contextlib import suppress
from decimal import Decimal

import pytest
from sqlalchemy import text

from extensions import db
from models import Donation, Package, PackagePurchase
from services.webhook_service import WebhookService


@pytest.fixture(autouse=True)
def _app_context(app):
    with app.app_context():
        yield


@pytest.fixture(autouse=True)
def _transaction_rollback(db_session):
    yield
    db_session.rollback()


def _package(db_session):
    pkg = Package(
        name_ar="باقة",
        name_en="Package",
        slug=f"w3d-pkg-{uuid.uuid4().hex[:8]}",
        price=Decimal("99"),
        currency="USD",
        is_active=True,
    )
    db_session.add(pkg)
    db_session.flush()
    return pkg


def _purchase(db_session, pkg, *, tenant_id=None, payment_id=None, **kwargs):
    row = PackagePurchase(
        tenant_id=tenant_id,
        package_id=pkg.id,
        customer_name="Buyer",
        customer_email="buyer@example.com",
        payment_method="crypto",
        payment_status=kwargs.get("payment_status", "pending"),
        activation_status=kwargs.get("activation_status", "pending"),
        payment_details=kwargs.get("payment_details"),
        amount_paid=99.0,
        currency="USD",
        transaction_id=payment_id or f"w3d-pay-{uuid.uuid4().hex[:10]}",
    )
    db_session.add(row)
    db_session.flush()
    return row


def _donation(db_session, **kwargs):
    row = Donation(
        amount_usd=Decimal("25"),
        payment_method="crypto",
        transaction_hash=kwargs.get("transaction_hash", f"w3d-don-{uuid.uuid4().hex[:10]}"),
        status=kwargs.get("status", "completed"),
        gateway_status=kwargs.get("gateway_status", "pending"),
        gateway_name="nowpayments",
    )
    db_session.add(row)
    db_session.flush()
    return row


def _count_commits(mocker, db_session):
    """Wrap the real commit so the boundary count is observable."""
    real_commit = db.session.commit
    commits: list[int] = []

    def _commit():
        commits.append(1)
        return real_commit()

    mocker.patch.object(db.session, "commit", side_effect=_commit)
    return commits


class TestPurchaseSingleBoundary:
    def test_finished_path_commits_once_and_provisions_flush_only(self, db_session, sample_tenant, mocker):
        pkg = _package(db_session)
        purchase = _purchase(
            db_session,
            pkg,
            tenant_id=sample_tenant.id,
            payment_id=f"w3d-one-{uuid.uuid4().hex[:8]}",
        )
        notify = mocker.patch("services.webhook_service.NotificationService.notify_purchase_activated")
        provision = mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            return_value={"tenant_id": sample_tenant.id},
        )
        commits = _count_commits(mocker, db_session)

        result = WebhookService._process_purchase_webhook(
            {"payment_id": purchase.transaction_id, "payment_status": "finished"}
        )

        assert result["success"] is True
        assert commits == [1], "the handler must own exactly one commit boundary"
        provision.assert_called_once()
        assert provision.call_args.kwargs["commit"] is False
        notify.assert_called_once()

    def test_replay_refreshes_signed_gateway_status(self, db_session):
        pkg = _package(db_session)
        purchase = _purchase(
            db_session,
            pkg,
            payment_status="completed",
            activation_status="activated",
            payment_details={"gateway_status": "pending", "gateway_raw_status": "waiting"},
            payment_id=f"w3d-replay-{uuid.uuid4().hex[:8]}",
        )
        purchase_id = purchase.id

        result = WebhookService._process_purchase_webhook(
            {"payment_id": purchase.transaction_id, "payment_status": "finished"}
        )

        assert "idempotent" in result["message"]
        db_session.expire_all()
        stored = db_session.get(PackagePurchase, purchase_id)
        assert stored.payment_details["gateway_status"] == "completed"
        assert stored.payment_details["gateway_raw_status"] == "finished"

    def test_failed_provisioning_rolls_back_and_leaves_session_clean(self, db_session, sample_tenant, mocker):
        pkg = _package(db_session)
        purchase = _purchase(
            db_session,
            pkg,
            tenant_id=sample_tenant.id,
            payment_id=f"w3d-fail-{uuid.uuid4().hex[:8]}",
        )
        mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=ValueError("provision boom"),
        )

        with pytest.raises(ValueError, match="provision boom"):
            WebhookService._process_purchase_webhook(
                {"payment_id": purchase.transaction_id, "payment_status": "finished"}
            )

        assert db.session.execute(text("SELECT 1")).scalar() == 1


class TestDonationSingleBoundary:
    def test_finished_path_commits_once(self, db_session, mocker):
        donation = _donation(db_session, status="pending")
        mocker.patch(
            "services.donation_gl_service.DonationGLService.complete_donation",
            return_value=True,
        )
        mocker.patch("services.webhook_service.NotificationService.notify_payment_received")
        commits = _count_commits(mocker, db_session)

        result = WebhookService._process_donation_webhook(
            {"payment_id": donation.transaction_hash, "payment_status": "finished"}
        )

        assert result["success"] is True
        assert commits == [1], "complete_donation's nested savepoint must not add a commit"

    def test_replay_refreshes_signed_gateway_status(self, db_session):
        donation = _donation(db_session, status="completed", gateway_status="pending")
        donation_id = donation.id

        result = WebhookService._process_donation_webhook(
            {"payment_id": donation.transaction_hash, "payment_status": "finished"}
        )

        assert "idempotent" in result["message"]
        db_session.expire_all()
        assert db_session.get(Donation, donation_id).gateway_status == "completed"


class TestDispatchFailureClearsSession:
    def test_aborted_statement_is_cleared_and_error_preserved(self, db_session, mocker, caplog):
        def _boom(*_args, **_kwargs):
            with suppress(Exception):
                db.session.execute(text("SELECT 1/0"))  # aborts the transaction
            raise RuntimeError("dispatch boom")

        mocker.patch.object(WebhookService, "_process_purchase_webhook", side_effect=_boom)

        result = WebhookService.process_nowpayments_webhook(
            {"order_id": "PURCHASE_w3d", "payment_id": "w3d-dispatch", "payment_status": "finished"}
        )

        assert result["success"] is False
        assert "dispatch boom" in caplog.text
        # Without the explicit release_session() this raises InFailedSqlTransaction.
        assert db.session.execute(text("SELECT 1")).scalar() == 1
