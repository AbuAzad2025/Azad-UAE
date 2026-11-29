"""Wave 5E / T-14 — locked settlement/payout reads.

``_locked_all`` used to swallow *any* exception from ``with_for_update()`` and
return an unlocked ``query.all()``, so two concurrent payouts both succeeded.
It now uses the repository's savepoint + NOWAIT + retry idiom and re-raises
genuine failures; there is no unlocked read.
"""

from __future__ import annotations

import threading
import uuid
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Query

from services.azad_platform_fee_service import AzadPlatformFeeService


def _lock_error(code="55P03", message="could not obtain lock"):
    err = OperationalError("SELECT ... FOR UPDATE NOWAIT", {}, Exception(message))
    err.pgcode = code
    return err


class TestLockedAll:
    def test_uses_nowait_savepoint_and_retries_lock_contention(self, mocker):
        from models import AzadPlatformFee

        q = MagicMock(spec=Query)
        fee = MagicMock(spec=AzadPlatformFee, id=1)
        q.with_for_update.return_value.all.side_effect = [_lock_error(), [fee]]
        dbmock = mocker.patch("services.azad_platform_fee_service.db")
        savepoint = MagicMock()
        dbmock.session.begin_nested.return_value = savepoint
        mocker.patch("services.stock_service.time.sleep")

        assert AzadPlatformFeeService._locked_all(q) == [fee]
        q.with_for_update.assert_called_once_with(nowait=True)
        savepoint.rollback.assert_called_once()
        savepoint.commit.assert_called_once()
        q.all.assert_not_called()

    def test_non_lock_failure_is_reraised_not_read_unlocked(self, mocker):
        q = MagicMock(spec=Query)
        q.with_for_update.return_value.all.side_effect = RuntimeError("boom")
        mocker.patch("services.azad_platform_fee_service.db")

        with pytest.raises(RuntimeError, match="boom"):
            AzadPlatformFeeService._locked_all(q)
        q.all.assert_not_called()

    def test_integrity_violation_is_reraised(self, mocker):
        q = MagicMock(spec=Query)
        err = IntegrityError("INSERT", {}, Exception("unique violation"))
        err.pgcode = "23505"
        q.with_for_update.return_value.all.side_effect = err
        mocker.patch("services.azad_platform_fee_service.db")

        with pytest.raises(IntegrityError):
            AzadPlatformFeeService._locked_all(q)
        q.all.assert_not_called()

    def test_exhausted_lock_retries_propagate(self, mocker):
        q = MagicMock(spec=Query)
        q.with_for_update.return_value.all.side_effect = _lock_error()
        dbmock = mocker.patch("services.azad_platform_fee_service.db")
        savepoint = MagicMock()
        dbmock.session.begin_nested.return_value = savepoint
        mocker.patch("services.stock_service._MAX_LOCK_RETRIES", 1)
        mocker.patch("services.stock_service.time.sleep")

        with pytest.raises(OperationalError):
            AzadPlatformFeeService._locked_all(q)
        savepoint.commit.assert_not_called()
        q.all.assert_not_called()

    def test_query_double_still_reads_all(self, mocker):
        # Existing unit tests stub ``query.all()`` on a plain MagicMock query.
        q = MagicMock()
        q.all.return_value = ["row"]
        assert AzadPlatformFeeService._locked_all(q) == ["row"]
        q.with_for_update.assert_not_called()


class TestConcurrentPayout:
    def test_concurrent_confirmation_produces_single_payout(
        self, app, db_session, sample_tenant, sample_user, online_sale, mocker
    ):
        """Two simultaneous confirmations settle one fee and write one payout."""
        from models import AzadPlatformFee, PaymentTransaction, PaymentVault
        from utils.tenanting import without_tenant_scope

        # GL legs and the FX rate are orthogonal to the locking question.
        mocker.patch.object(AzadPlatformFeeService, "_post_confirmation_entries")
        mocker.patch(
            "services.exchange_rate_service.ExchangeRateService.resolve_exchange_rate_for_transaction",
            return_value={"rate": Decimal("3.6725")},
        )
        mocker.patch("services.stock_service._MAX_LOCK_RETRIES", 5)

        vault = PaymentVault(
            tenant_id=None,
            vault_password_hash="not-a-real-hash",
            vault_name="Platform Vault",
            is_locked=True,
        )
        db_session.add(vault)
        db_session.flush()

        fee = AzadPlatformFee(
            idempotency_key=f"w5e-{uuid.uuid4().hex}",
            tenant_id=sample_tenant.id,
            sale_id=online_sale.id,
            vault_id=vault.id,
            rate_percent=Decimal("1"),
            base_amount_aed=Decimal("100"),
            fee_amount_aed=Decimal("1"),
            payment_channel="online_pay",
            gateway_name="nowpayments",
            status="settled",
            gl_posted=True,
        )
        db_session.add(fee)
        db_session.commit()
        fee_id = fee.id
        confirmed_by = sample_user.id

        with without_tenant_scope():
            baseline = PaymentTransaction.query.filter(
                PaymentTransaction.customer_name == "Azad Platform Settlements"
            ).count()

        barrier = threading.Barrier(2)
        results = [None, None]

        def worker(index):
            with app.app_context():
                try:
                    barrier.wait(timeout=30)
                    results[index] = (
                        "ok",
                        AzadPlatformFeeService.confirm_settlement_paid(fee_id, confirmed_by=confirmed_by),
                    )
                except Exception as exc:  # noqa: BLE001 - recorded for the assertion
                    results[index] = ("error", exc)
                finally:
                    db_session.remove()

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=90)

        assert all(result is not None for result in results), "a payout worker did not finish"
        assert sum(1 for result in results if result[0] == "ok") == 1, results
        with without_tenant_scope():
            after = PaymentTransaction.query.filter(
                PaymentTransaction.customer_name == "Azad Platform Settlements"
            ).count()
        assert after - baseline == 1
