"""Azad platform fee accruals for tenant online-store payments."""

from __future__ import annotations

from datetime import UTC
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app
from flask_babel import gettext

from extensions import db
from models import AzadPlatformFee
from models.payment_vault import PaymentTransaction, PaymentVault
from services.gl_posting import post_or_fail
from services.gl_service import GLService
from utils.currency_utils import resolve_tenant_base_currency
from utils.db_safety import atomic_transaction
from utils.gl_reference_types import GLRef
from utils.tax_settings import _resolve_main_branch


class AzadPlatformFeeService:
    @staticmethod
    def _get_rate(tenant_id=None):
        """Read platform fee rate from SystemSettings (owner-configurable)."""
        from models import SystemSettings

        settings = SystemSettings.get_current()
        stored = settings.azad_platform_fee_rate
        rate = Decimal(str(stored if stored is not None else "1.00"))
        return (rate / Decimal("100")).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), rate

    @staticmethod
    def is_online_store_transaction(sale) -> bool:
        """True for online-store sales paid through the online gateway channel."""
        if getattr(sale, "source", None) != "online_store":
            return False
        channel = (getattr(sale, "checkout_payment_method", None) or "").strip().lower()
        gateway_ref = (getattr(sale, "checkout_gateway_ref", None) or "").strip()
        return channel == "online_pay" or bool(gateway_ref)

    @staticmethod
    def offline_channels_enabled() -> bool:
        """Owner toggle: accrue platform fee on non-gateway channels too (COD, bank transfer, e-wallet)."""
        from models import SystemSettings

        settings = SystemSettings.get_current()
        flag = getattr(settings, "azad_platform_fee_include_offline", None)
        return True if flag is None else bool(flag)

    @staticmethod
    def should_record_fee(sale) -> bool:
        """Fee applies to every online-store sale. Offline channels require the owner toggle."""
        if getattr(sale, "source", None) != "online_store":
            return False
        if AzadPlatformFeeService.is_online_store_transaction(sale):
            return True
        return AzadPlatformFeeService.offline_channels_enabled()

    @staticmethod
    def _base_amount_aed(sale, payment=None) -> Decimal:
        """The fee base is the sale's VAT/shipping-free taxable amount.

        A gross amount (or a payment amount that happens to include tax) would
        make the platform take a cut of money that was never the tenant's
        revenue. Legacy sales without a computed base fall back to the sale's
        own recorded amount; a payment amount is only a last resort for mocks
        and pre-taxable-amount rows.
        """
        taxable = getattr(sale, "taxable_amount", None)
        amount = None
        if isinstance(taxable, (Decimal, int, float, str)) and not isinstance(taxable, bool):
            try:
                amount = Decimal(str(taxable))
            except Exception:
                amount = None
        if amount is None:
            if payment is not None and getattr(payment, "amount_aed", None) is not None:
                amount = Decimal(str(payment.amount_aed or 0))
            else:
                amount = Decimal(str(getattr(sale, "amount_aed", None) or getattr(sale, "total_amount", 0) or 0))
        return amount.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    @staticmethod
    def _locked_all(query):
        """Return every row of ``query`` selected under a row-level lock.

        Real queries are executed with ``FOR UPDATE NOWAIT`` inside a savepoint;
        only transient lock contention (PostgreSQL 55P03 / 40P01) is retried,
        with backoff. Every other failure is re-raised. There is deliberately
        no unlocked fallback: silently falling back to ``query.all()`` on a
        lock failure is exactly how two concurrent settle/payout calls both
        succeed and double-post the same fees.

        Query doubles that stub ``query.all()`` cannot be row-locked and are
        read directly; they never reach a real session.
        """
        from sqlalchemy.orm import Query

        if not isinstance(query, Query):
            rows = query.all()
            return rows if isinstance(rows, list) else []

        import secrets
        import time

        from sqlalchemy.exc import IntegrityError, OperationalError

        from services.stock_service import _BASE_LOCK_RETRY_DELAY, _MAX_LOCK_RETRIES

        locked = query.with_for_update(nowait=True)
        for attempt in range(1, _MAX_LOCK_RETRIES + 1):
            savepoint = db.session.begin_nested()
            try:
                rows = locked.all()
                savepoint.commit()
                return rows
            except (OperationalError, IntegrityError) as exc:
                savepoint.rollback()
                is_lock_error = (
                    getattr(exc, "pgcode", None) in ("55P03", "40P01")
                    or "could not obtain lock" in str(exc).lower()
                    or "deadlock detected" in str(exc).lower()
                )
                if not is_lock_error:
                    raise
                if attempt == _MAX_LOCK_RETRIES:
                    current_app.logger.critical(
                        "Platform fee row lock failed after %d attempts — refusing to settle/payout unlocked.",
                        _MAX_LOCK_RETRIES,
                    )
                    raise
                current_app.logger.warning(
                    "Platform fee lock contention (attempt %d/%d) — retrying.",
                    attempt,
                    _MAX_LOCK_RETRIES,
                )
                # Jitter only prevents a thundering herd; SystemRandom keeps
                # Bandit's B311 happy and costs nothing at this call rate.
                time.sleep(_BASE_LOCK_RETRY_DELAY * (2 ** (attempt - 1)) + secrets.SystemRandom().uniform(0, 0.05))
        raise RuntimeError("Failed to acquire platform fee row lock")  # pragma: no cover

    @staticmethod
    def _conditional_status_update(fee, expected: str, values: dict) -> bool:
        """Only change status if the row is still in the expected state."""
        changed = AzadPlatformFee.query.filter_by(id=fee.id, status=expected).update(values, synchronize_session=False)
        for key, value in values.items():
            setattr(fee, key, value)
        return bool(changed)

    @staticmethod
    def _idempotency_key(sale, payment=None, gateway_reference=None) -> str:
        tenant_id = int(sale.tenant_id)
        sale_id = int(sale.id)
        ref = gateway_reference or getattr(sale, "checkout_gateway_ref", None) or getattr(payment, "id", None) or "sale"
        return f"store-online:{tenant_id}:{sale_id}:{ref}"

    @staticmethod
    def record_store_online_fee(
        sale,
        *,
        payment=None,
        payment_channel=None,
        gateway_name="nowpayments",
        gateway_reference=None,
    ) -> AzadPlatformFee | None:
        """Record and post Azad's platform share for a confirmed online-store sale (any channel)."""
        if not AzadPlatformFeeService.should_record_fee(sale):
            return None

        tenant_id = getattr(sale, "tenant_id", None)
        if tenant_id is None:
            raise ValueError("Online store sale is missing tenant_id.")

        # Freeze the key and the base on first accrual. A later webhook for the
        # same sale may carry a different gateway reference; it must not create
        # a second fee or recompute a different base.
        by_sale = AzadPlatformFee.query.filter_by(tenant_id=int(tenant_id), sale_id=int(sale.id)).first()
        key = (
            by_sale.idempotency_key
            if by_sale is not None
            else AzadPlatformFeeService._idempotency_key(sale, payment, gateway_reference)
        )
        existing = AzadPlatformFee.query.filter_by(idempotency_key=key, tenant_id=int(tenant_id)).first()
        if existing:
            return existing

        base_amount = (
            Decimal(str(by_sale.base_amount_aed or 0))
            if by_sale is not None
            else AzadPlatformFeeService._base_amount_aed(sale, payment)
        )
        if base_amount <= Decimal("0"):
            return None

        rate_decimal, rate_percent = AzadPlatformFeeService._get_rate(tenant_id)
        fee_amount = (base_amount * rate_decimal).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if fee_amount <= Decimal("0"):
            return None

        vault = PaymentVault.get_platform_vault()
        if vault is None:
            raise ValueError("Platform vault does not exist — cannot accrue platform fee.")
        fee = AzadPlatformFee(
            idempotency_key=key,
            tenant_id=int(tenant_id or 0),
            sale_id=int(sale.id),
            payment_id=getattr(payment, "id", None),
            vault_id=vault.id,
            rate_percent=rate_percent,
            base_amount_aed=base_amount,
            fee_amount_aed=fee_amount,
            payment_channel=(payment_channel or getattr(sale, "checkout_payment_method", None) or "online_pay")[:50],
            gateway_name=gateway_name,
            gateway_reference=(gateway_reference or getattr(sale, "checkout_gateway_ref", None) or "")[:120],
            status="accrued",
        )
        db.session.add(fee)
        db.session.flush()

        GLService.ensure_core_accounts(tenant_id=int(tenant_id or 0))
        post_or_fail(
            [
                {
                    "account": GLService.get_account_code_for_concept(
                        "COMMISSION_EXPENSE",
                        branch_id=getattr(sale, "branch_id", None),
                        tenant_id=int(tenant_id or 0),
                    ),
                    "concept_code": "COMMISSION_EXPENSE",
                    "debit": fee_amount,
                    "description": f"Azad online platform fee {rate_percent}% - {sale.sale_number}",
                },
                {
                    "account": GLService.get_account_code_for_concept(
                        "AZAD_PLATFORM_PAYABLE",
                        branch_id=getattr(sale, "branch_id", None),
                        tenant_id=int(tenant_id or 0),
                    ),
                    "concept_code": "AZAD_PLATFORM_PAYABLE",
                    "credit": fee_amount,
                    "description": f"Azad payable - online platform fee {sale.sale_number}",
                },
            ],
            description=f"Azad platform fee ({rate_percent}%) {sale.sale_number}",
            reference_type=GLRef.AZAD_PLATFORM_FEE,
            reference_id=fee.id,
            exchange_rate=Decimal("1"),
            branch_id=getattr(sale, "branch_id", None),
            tenant_id=int(tenant_id or 0),
            idempotency_key=f"platform-fee-accrual:{key}",
        )
        fee.gl_posted = True
        current_app.logger.info("Azad platform fee accrued: sale=%s fee=%s", sale.sale_number, fee_amount)
        return fee

    @staticmethod
    def get_accrued_summary(tenant_id=None):
        """Return total accrued (unapproved) platform fees per tenant."""
        from sqlalchemy import func

        q = db.session.query(
            AzadPlatformFee.tenant_id,
            func.coalesce(func.sum(AzadPlatformFee.fee_amount_aed), 0).label("total"),
        ).filter(AzadPlatformFee.status == "accrued")
        if tenant_id:
            q = q.filter(AzadPlatformFee.tenant_id == tenant_id)
        q = q.group_by(AzadPlatformFee.tenant_id)
        return [
            {
                "tenant_id": row.tenant_id,
                "total_fee_aed": Decimal(str(row.total)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP),
            }
            for row in q.all()
        ]

    @staticmethod
    def get_settlement_report(tenant_id=None, date_from=None, date_to=None):
        """Return detailed settlement-ready fees."""
        q = AzadPlatformFee.query.filter(AzadPlatformFee.status.in_(["accrued", "settled", "paid"]))
        if tenant_id:
            q = q.filter(AzadPlatformFee.tenant_id == tenant_id)
        if date_from:
            q = q.filter(AzadPlatformFee.created_at >= date_from)
        if date_to:
            q = q.filter(AzadPlatformFee.created_at <= date_to)
        q = q.order_by(AzadPlatformFee.created_at.desc())
        items = q.all()
        total = sum((Decimal(str(f.fee_amount_aed or 0)) for f in items), Decimal("0"))
        return {
            "items": items,
            "total_fee_aed": total.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP),
            "count": len(items),
        }

    @staticmethod
    def settle_fees(tenant_ids, settlement_date=None, payment_method="bank"):
        """Settle accrued platform fees for a tenant.

        Posts tenant-side GL (azad_platform_payable -> bank) and marks fees as 'settled'.
        This recognises the tenant's payment of accrued fees to the platform
        (accounting settlement).  Use confirm_settlement_paid() for the actual
        platform-side payout confirmation.
        """
        from datetime import datetime

        settlement_date = settlement_date or datetime.now(UTC)
        if isinstance(tenant_ids, int):
            tenant_ids = [tenant_ids]
        results = []
        for tid in tenant_ids:
            fees = AzadPlatformFeeService._locked_all(
                AzadPlatformFee.query.filter_by(tenant_id=tid, status="accrued", gl_posted=True)
            )
            if not fees:
                continue
            total = sum((Decimal(str(f.fee_amount_aed or 0)) for f in fees), Decimal("0"))
            if total <= Decimal("0"):
                continue
            lines = [
                {
                    "account": GLService.get_account_code_for_concept(
                        "AZAD_PLATFORM_PAYABLE",
                        branch_id=_resolve_main_branch(tid),
                        tenant_id=tid,
                    ),
                    "concept_code": "AZAD_PLATFORM_PAYABLE",
                    "debit": total,
                    "description": gettext(f"تسوية رسوم منصة أزاد — {len(fees)} سجل"),
                },
                {
                    "account": GLService.get_default_liquidity_account(
                        "bank" if payment_method == "bank" else "cash",
                        branch_id=_resolve_main_branch(tid),
                        tenant_id=tid,
                    ),
                    "concept_code": "BANK" if payment_method == "bank" else "CASH",
                    "credit": total,
                    "description": gettext(
                        f"دفع رسوم منصة أزاد — {total} {resolve_tenant_base_currency(tenant_id=tid)}"
                    ),
                },
            ]
            settlement_day = getattr(settlement_date, "date", lambda: settlement_date)()
            post_or_fail(
                lines,
                description=gettext(f"تسوية رسوم منصة أزاد — Tenant {tid}"),
                reference_type=GLRef.AZAD_PLATFORM_FEE,
                reference_id=fees[0].id,
                date=settlement_date,
                exchange_rate=Decimal("1"),
                branch_id=_resolve_main_branch(tid),
                tenant_id=tid,
                idempotency_key=f"platform-fee-settle:{tid}:{settlement_day}",
            )
            for fee in fees:
                AzadPlatformFeeService._conditional_status_update(fee, "accrued", {"status": "settled"})
            with atomic_transaction("settle_platform_fees"):
                db.session.flush()
            results.append(
                {
                    "tenant_id": tid,
                    "fee_count": len(fees),
                    "total_aed": total.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP),
                }
            )
            current_app.logger.info(
                "Platform fees settled: tenant=%s count=%s total=%s",
                tid,
                len(fees),
                total,
            )
        return results

    @staticmethod
    def _post_confirmation_entries(fees) -> None:
        """Platform-side GL on confirmation: revenue plus 2180 → 2182."""
        from services.donation_gl_service import DonationGLService

        for fee in fees:
            tenant_id = getattr(fee, "tenant_id", None)
            fee_id = getattr(fee, "id", None)
            if not isinstance(tenant_id, int) or not isinstance(fee_id, int):
                continue  # no chart to post into (mocked / legacy row)
            amount = Decimal(str(getattr(fee, "fee_amount_aed", 0) or 0)).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
            DonationGLService.post_platform_side_revenue(
                tenant_id=tenant_id,
                amount=amount,
                revenue_concept="AZAD_SUBSCRIPTION_REVENUE",
                reference_type=GLRef.AZAD_PLATFORM_FEE,
                reference_id=fee_id,
                idempotency_key=f"platform-fee-revenue:{fee_id}",
                description=f"Azad platform fee revenue #{fee_id}",
                post_fn=post_or_fail,
            )
            DonationGLService.post_platform_payable_transfer(
                tenant_id=tenant_id,
                amount=amount,
                reference_type=GLRef.AZAD_PLATFORM_FEE,
                reference_id=fee_id,
                idempotency_key=f"platform-fee-transfer:{fee_id}",
                description=f"Azad platform fee paid #{fee_id}",
                post_fn=post_or_fail,
            )

    @staticmethod
    def confirm_settlement_paid(fee_ids, confirmed_by=None):
        """Mark settled platform fees as paid and record platform-side vault evidence.

        Creates one PaymentTransaction in the platform vault (tenant-less) as
        evidence of real-world receipt and stamps each fee with the collector.
        Idempotent per fee: fees already marked paid are skipped by the
        settled-only filter above.

        Args:
            fee_ids: single fee ID or list of fee IDs.
            confirmed_by: platform-owner user id confirming receipt (optional).

        Returns:
            dict with transaction_id, count, total_aed.
        """
        from datetime import datetime

        from utils.helpers import generate_number

        if isinstance(fee_ids, int):
            fee_ids = [fee_ids]
        fees = AzadPlatformFeeService._locked_all(
            AzadPlatformFee.query.filter(
                AzadPlatformFee.id.in_(fee_ids),
                AzadPlatformFee.status == "settled",
            )
        )
        if not fees:
            raise ValueError("No settled fees found for the given IDs.")
        vault = PaymentVault.get_platform_vault()
        if not vault:
            raise ValueError("Platform vault does not exist — cannot record payout.")
        total_aed = sum((Decimal(str(f.fee_amount_aed or 0)) for f in fees), Decimal("0"))
        if total_aed <= Decimal("0"):
            raise ValueError("Total payout amount is zero.")
        # Platform books its own revenue and clears the tenant payable on
        # confirmation, not when the fee merely accrues. Both legs carry a key
        # derived from the fee id, so a retried confirmation cannot double-post.
        AzadPlatformFeeService._post_confirmation_entries(fees)
        # Every vault report sums amount_usd as USD. Each fee was accrued in
        # its tenant's base currency (stored in the legacy fee_amount_aed
        # field), so convert fee by fee from that base instead of assuming AED.
        from services.exchange_rate_service import ExchangeRateService
        from utils.currency_utils import convert_and_quantize_aed

        amount_usd = Decimal("0")
        for fee in fees:
            fee_amount = Decimal(str(fee.fee_amount_aed or 0))
            if fee_amount <= 0:
                continue
            source_currency = resolve_tenant_base_currency(tenant_id=fee.tenant_id)
            if source_currency == "USD":
                usd_rate = Decimal("1")
            else:
                rate_info = ExchangeRateService.resolve_exchange_rate_for_transaction(source_currency, "USD")
                usd_rate = Decimal(str((rate_info or {}).get("rate") or 0))
            if usd_rate <= 0:
                raise ValueError(
                    f"Cannot record payout: no valid {source_currency}→USD exchange rate is available."
                )
            amount_usd += convert_and_quantize_aed(fee_amount, source_currency, usd_rate, base_currency="USD")
        txn_id = f"PLATFORM-SETTLE-{generate_number('SETT', PaymentTransaction, 'transaction_id')}"
        txn = PaymentTransaction(
            tenant_id=None,
            transaction_id=txn_id,
            amount_usd=amount_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            amount_crypto=amount_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            crypto_currency="USD",
            payment_status="completed",
            payment_method="bank",
            customer_name="Azad Platform Settlements",
        )
        from utils.tenanting import without_tenant_scope

        collected_at = datetime.now(UTC)
        # The vault receipt is tenant-less. Every ORM mutation that can trigger
        # an autoflush (relationship append, conditional fee updates) must stay
        # inside without_tenant_scope, otherwise the write guard stamps the
        # active tenant onto the receipt and breaks the tenant/vault FK.
        with without_tenant_scope(), atomic_transaction("confirm_settlement_paid"):
            vault.transactions.append(txn)
            for fee in fees:
                AzadPlatformFeeService._conditional_status_update(
                    fee,
                    "settled",
                    {
                        "status": "paid",
                        "collected_at": collected_at,
                        "confirmed_by": confirmed_by,
                    },
                )
            db.session.flush()
        current_app.logger.info(
            "Platform settlement paid: txn=%s fees=%d total=%s",
            txn_id,
            len(fees),
            total_aed,
        )
        return {
            "transaction_id": txn_id,
            "count": len(fees),
            "total_aed": total_aed.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP),
            "total_usd": amount_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        }
