"""Wave 3H — the legacy NOWPayments IPN owns its single commit boundary.

``DonationGLService.complete_donation`` is flush-only by default. This static
callback is a genuine entry point (the verified ``/auth/payment/callback``
route has no boundary of its own), so the completed branch asks for exactly one
commit there. No outer ``atomic_transaction`` is opened in the service: doing
both would nest the commit.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from extensions import db
from models import Donation
from services.nowpayments_service import NOWPaymentsService


@pytest.fixture(autouse=True)
def _app_context(app):
    with app.app_context():
        yield


@pytest.fixture
def svc():
    service = NOWPaymentsService()
    service.api_key = "w3h-api-key"
    service.api_url = "https://api.nowpayments.test/v1"
    service.ipn_secret = "w3h-ipn-secret"
    return service


def _donation(db_session, payment_id):
    row = Donation(
        amount_usd=Decimal("20"),
        payment_method="crypto",
        crypto_type="btc",
        transaction_hash=payment_id,
        gateway_transaction_id=payment_id,
        status="pending",
        gateway_name="nowpayments",
    )
    db_session.add(row)
    db_session.commit()
    return row


def _stored_status(payment_id):
    with db.engine.connect() as conn:
        return conn.execute(
            text("SELECT status, gateway_status FROM donations WHERE gateway_transaction_id = :pid"),
            {"pid": payment_id},
        ).fetchone()


def _cleanup(db_session, donation):
    try:
        db_session.delete(donation)
        db_session.commit()
    except Exception:
        db_session.rollback()


class TestCompletedCallbackBoundary:
    def test_completed_callback_commits_once_and_persists(self, svc, db_session, mocker):
        payment_id = f"w3h-np-{uuid.uuid4().hex[:12]}"
        donation = _donation(db_session, payment_id)

        commits: list[int] = []
        original_commit = db.session.commit

        def counted_commit():
            commits.append(1)
            return original_commit()

        mocker.patch.object(db.session, "commit", side_effect=counted_commit)
        try:
            assert svc.process_payment_callback({"payment_id": payment_id, "payment_status": "finished"}) is True
            # The service opens no boundary of its own; the one commit comes
            # from complete_donation(commit=True) at this entry point.
            assert len(commits) == 1
            stored = _stored_status(payment_id)
            assert stored is not None
            assert stored.status == "completed"
            assert stored.gateway_status == "completed"
        finally:
            _cleanup(db_session, donation)

    def test_completed_callback_asks_for_standalone_commit(self, svc, db_session, mocker):
        payment_id = f"w3h-np-contract-{uuid.uuid4().hex[:12]}"
        donation = _donation(db_session, payment_id)
        complete = mocker.patch(
            "services.donation_gl_service.DonationGLService.complete_donation",
            return_value=True,
        )
        commit = mocker.patch.object(db.session, "commit")
        try:
            assert svc.process_payment_callback({"payment_id": payment_id, "payment_status": "finished"}) is True
            complete.assert_called_once()
            assert complete.call_args.args[0].id == donation.id
            assert complete.call_args.kwargs == {
                "source": "nowpayments_callback",
                "commit": True,
            }
            # No second (or nested) commit in the callback itself.
            commit.assert_not_called()
        finally:
            _cleanup(db_session, donation)

    def test_failure_after_flush_rolls_back_everything(self, svc, db_session, mocker):
        payment_id = f"w3h-np-rb-{uuid.uuid4().hex[:12]}"
        donation = _donation(db_session, payment_id)

        def fail_after_flush(rows_donation, **_kwargs):
            rows_donation.status = "completed"
            db.session.flush()
            raise RuntimeError("platform receipt down")

        mocker.patch(
            "services.donation_gl_service.DonationGLService._platform_receipt_rows",
            side_effect=fail_after_flush,
        )
        commits: list[int] = []
        original_commit = db.session.commit

        def counted_commit():
            commits.append(1)
            return original_commit()

        mocker.patch.object(db.session, "commit", side_effect=counted_commit)
        try:
            assert svc.process_payment_callback({"payment_id": payment_id, "payment_status": "finished"}) is False
            assert commits == []
            stored = _stored_status(payment_id)
            assert stored is not None
            # Both the status flip and the signed gateway stamp were in the
            # transaction that rolled back.
            assert stored.status == "pending"
            assert stored.gateway_status is None
        finally:
            _cleanup(db_session, donation)
