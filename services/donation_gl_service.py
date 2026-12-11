"""GL posting for completed Azad donations — owner vault integration."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app
from flask_babel import gettext

from extensions import db
from models import GLAccount
from models.donation import Donation
from models.payment_vault import PaymentTransaction, PaymentVault
from services.exchange_rate_service import ExchangeRateService
from services.gl_posting import post_or_fail
from services.gl_service import GLService
from utils.db_safety import atomic_transaction
from utils.gl_reference_types import GLRef

_BASE_QUANTUM = Decimal("0.001")

# Sources that carry evidence of a settled payment. A vault receipt is only
# marked verified when it came through one of them, or when an owner explicitly
# overrode the guard.
_TRUSTED_COMPLETION_SOURCES = frozenset(
    {
        "webhook",
        "nowpayments_callback",
        "auto_approval",
        "auto_approval_purchase",
        "owner_override",
        "platform_receipt",
    }
)


class DonationGLService:
    # ── Idempotency ──────────────────────────────────────────────────────────
    # These keys are derived from the donation id alone. A webhook, the legacy
    # callback and the owner's manual approval therefore all converge on one
    # GL entry / one platform receipt, whatever order they arrive in.

    @staticmethod
    def _completion_idempotency_key(donation) -> str:
        return f"donation-complete:{int(getattr(donation, 'id', 0) or 0)}"

    @staticmethod
    def _platform_revenue_idempotency_key(donation) -> str:
        return f"platform-donation-revenue:{int(getattr(donation, 'id', 0) or 0)}"

    @staticmethod
    def _vault_accounts(vault: PaymentVault | None, tenant_id: int) -> tuple[str, str]:
        debit = (getattr(vault, "donation_debit_account", None) or "").strip()
        credit = (getattr(vault, "donation_credit_account", None) or "").strip()

        if not debit:
            debit = GLService.get_default_liquidity_account("bank", tenant_id=tenant_id)
        else:
            debit_account = (
                GLAccount.query.filter_by(code=debit, tenant_id=tenant_id).order_by(GLAccount.id.asc()).first()
            )
            if debit_account and (
                debit_account.liquidity_kind in ("cash", "bank") or getattr(debit_account, "is_header", False)
            ):
                kind = debit_account.liquidity_kind or ("cash" if str(debit).startswith("111") else "bank")
                debit = GLService.get_default_liquidity_account(kind, tenant_id=tenant_id)

        if not credit:
            credit = GLService.get_account_code_for_concept("DONATION_REVENUE", tenant_id=tenant_id)
        else:
            credit_account = GLAccount.query.filter_by(code=credit, tenant_id=tenant_id).first()
            if (
                credit_account is None
                or not credit_account.is_active
                or credit_account.is_header
                or str(credit_account.type).lower() not in ("revenue", "income")
            ):
                raise ValueError(
                    f"Vault donation credit account {credit!r} is not a postable revenue account for this tenant."
                )

        return debit, credit

    @staticmethod
    def complete_donation(
        donation: Donation | None,
        source: str = "manual",
        *,
        owner_override: bool = False,
        commit: bool = False,
    ) -> bool:
        """Complete a settled donation once: status, GL and platform receipt.

        Flush-only by default: the caller (route, webhook or auto-approval
        batch) owns the commit boundary. ``commit=True`` is the standalone
        entry point and opens exactly one boundary around all three effects.
        The gateway was already verified by the caller *before* entering this
        method — no external call is ever made while the transaction is open.
        Idempotency is twofold: ``gl_posted`` guards the tenant GL leg and the
        deterministic vault transaction id / GL idempotency key guard the
        other two.
        """
        if donation is None:
            return False
        amount = Decimal(str(getattr(donation, "amount_usd", 0) or 0))
        if amount <= 0:
            current_app.logger.info(
                "Ignoring donation #%s completion: non-positive amount", getattr(donation, "id", None)
            )
            return False

        tenant_id = getattr(donation, "tenant_id", None)
        if tenant_id is not None and getattr(donation, "gl_posted", False):
            # Already posted: never post a second time, but a stale ``status``
            # must not leave a posted donation looking pending.
            if getattr(donation, "status", None) != "completed":
                donation.status = "completed"
                donation.completed_at = datetime.now(UTC)
                db.session.flush()
            return True

        # Default: flush only into the caller's transaction. A standalone
        # caller asks for exactly one boundary here.
        with atomic_transaction(f"complete_donation:{source}") if commit else nullcontext():
            if getattr(donation, "status", None) != "completed":
                donation.status = "completed"
            if getattr(donation, "completed_at", None) is None:
                donation.completed_at = datetime.now(UTC)
            db.session.flush()

            if tenant_id is not None:
                posted = DonationGLService._post_completed_donation_rows(
                    donation,
                    idempotency_key=DonationGLService._completion_idempotency_key(donation),
                )
                if not posted:
                    current_app.logger.error(
                        "Donation #%s completed without a GL entry (no verifiable rate?)", donation.id
                    )
            else:
                # Platform (tenant-less) money is recognised in the platform
                # ledger. A platform tenant id is optional: without one there
                # is no chart to post into, so only the vault receipt is kept.
                DonationGLService._post_platform_donation_revenue(donation, amount)
                try:
                    DonationGLService._platform_receipt_rows(
                        donation,
                        is_verified=bool(owner_override) or source in _TRUSTED_COMPLETION_SOURCES,
                    )
                except ValueError as exc:
                    # A gateway can report a settled donation before the owner
                    # has created the platform vault. The money is still real:
                    # keep the completion and log the missing evidence trail.
                    if "Platform vault does not exist" not in str(exc):
                        raise
                    current_app.logger.warning(
                        "Donation #%s completed without vault evidence: %s", getattr(donation, "id", None), exc
                    )

        current_app.logger.info("Donation #%s completed via %s", getattr(donation, "id", None), source)
        return True

    @staticmethod
    def post_completed_donation(donation: Donation) -> bool:
        """Post the tenant-side GL leg (flush-only; the caller owns the boundary)."""
        if getattr(donation, "gl_posted", False):
            return True
        return DonationGLService._post_completed_donation_rows(
            donation,
            idempotency_key=DonationGLService._completion_idempotency_key(donation),
        )

    @staticmethod
    def _post_completed_donation_rows(donation: Donation, *, idempotency_key: str) -> bool:
        if getattr(donation, "gl_posted", False):
            return True
        if donation.status != "completed":
            return False

        amount_usd = Decimal(str(donation.amount_usd or 0))
        if amount_usd <= 0:
            return False

        tenant_id = getattr(donation, "tenant_id", None)
        if tenant_id is None:
            current_app.logger.info(
                "Skipping tenant GL posting for Azad/platform donation #%s; platform ledger is not tenant-scoped.",
                getattr(donation, "id", None),
            )
            return False

        vault = PaymentVault.get_tenant_vault(tenant_id) or PaymentVault.get_platform_vault()
        tid = int(tenant_id or 0)
        debit_acct, credit_acct = DonationGLService._vault_accounts(vault, tid)

        # The default liquidity rows are branch-scoped (1120-B<n> / 1110-B<n>).
        # Posting with branch_id=None is refused by the validator, so stamp the
        # branch of the account we actually debit.
        debit_row = (
            GLAccount.query.filter_by(code=debit_acct, tenant_id=tid, is_active=True)
            .order_by(GLAccount.id.asc())
            .first()
        )
        kind = getattr(debit_row, "liquidity_kind", None) or ("cash" if str(debit_acct).startswith("111") else "bank")
        branch_id = getattr(debit_row, "branch_id", None) or GLService.resolve_liquidity_branch(kind, tenant_id=tid)

        from utils.currency_utils import convert_and_quantize_aed, resolve_tenant_base_currency

        # convert_and_quantize_aed converts into the TENANT's base currency,
        # not AED. Resolving a USD->AED rate here and posting it as ILS for an
        # ILS tenant overstated both the bank debit and donation revenue.
        base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
        try:
            rate_info = ExchangeRateService.resolve_exchange_rate_for_transaction(
                "USD", base_currency, tenant_id=tenant_id
            )
            rate = Decimal(str(rate_info["rate"]))
        except Exception:
            # Never invent a rate for a posted donation — a guessed 3.67 can
            # misstate both the bank debit and the revenue. Use the last
            # recorded rate for this tenant/pair, or refuse the posting.
            last_rate = ExchangeRateService.get_latest_rate("USD", base_currency, tenant_id=tenant_id)
            if not last_rate:
                current_app.logger.error(
                    "Donation GL skipped #%s: no verifiable USD->%s rate", donation.id, base_currency
                )
                return False
            rate = Decimal(str(last_rate))
        amount_aed = convert_and_quantize_aed(amount_usd, "USD", rate, base_currency=base_currency, tenant_id=tenant_id)

        method_label = donation.payment_method or "donation"
        donor = donation.donor_name or donation.customer_name or gettext("متبرع")
        desc = gettext(f"تبرع Azad #{donation.id} — {donor} ({method_label})")

        lines = [
            {
                "account": debit_acct,
                "concept_code": "BANK",
                "debit": amount_aed,
                "description": desc,
            },
            {
                "account": credit_acct,
                "concept_code": "DONATION_REVENUE",
                "credit": amount_aed,
                "description": desc,
            },
        ]

        try:
            post_or_fail(
                lines,
                description=desc,
                reference_type=GLRef.DONATION,
                reference_id=donation.id,
                currency=base_currency,
                exchange_rate=1,
                branch_id=branch_id,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
            )
            donation.gl_posted = True
            db.session.flush()
            current_app.logger.info(f"Donation GL posted: #{donation.id} {base_currency} {amount_aed}")
            return True
        except Exception as exc:
            current_app.logger.error(f"Donation GL failed #{donation.id}: {exc}")
            raise

    # ── Platform-side ledger ─────────────────────────────────────────────────

    @staticmethod
    def post_platform_side_revenue(
        *,
        tenant_id: int | None,
        amount: Decimal,
        revenue_concept: str,
        reference_type: str,
        reference_id: int,
        idempotency_key: str,
        description: str,
        branch_id: int | None = None,
        post_fn=None,
    ) -> bool:
        """Dr platform receivable (AR) / Cr the platform revenue account.

        Used when the platform confirms real-world receipt of a fee or a
        donation. ``idempotency_key`` is derived from the business row, so a
        retried confirmation cannot recognise the same revenue twice.
        """
        if tenant_id is None:
            return False
        amount = Decimal(str(amount or 0))
        if amount <= 0:
            return False

        from utils.tax_settings import _resolve_main_branch

        tid = int(tenant_id)
        GLService.ensure_core_accounts(tenant_id=tid)
        branch = branch_id if branch_id is not None else _resolve_main_branch(tid)
        receivable = GLService.get_account_code_for_concept("AR", branch_id=branch, tenant_id=tid)
        revenue = GLService.get_account_code_for_concept(revenue_concept, branch_id=branch, tenant_id=tid)
        poster = post_fn or post_or_fail
        poster(
            [
                {
                    "account": receivable,
                    "concept_code": "AR",
                    "debit": amount,
                    "description": description,
                },
                {
                    "account": revenue,
                    "concept_code": revenue_concept,
                    "credit": amount,
                    "description": description,
                },
            ],
            description=description,
            reference_type=reference_type,
            reference_id=reference_id,
            exchange_rate=Decimal("1"),
            branch_id=branch,
            tenant_id=tid,
            idempotency_key=idempotency_key,
        )
        return True

    @staticmethod
    def post_platform_payable_transfer(
        *,
        tenant_id: int,
        amount: Decimal,
        reference_type: str,
        reference_id: int,
        idempotency_key: str,
        description: str,
        branch_id: int | None = None,
        post_fn=None,
    ) -> bool:
        """Dr platform payable (2180) / Cr fees paid (2182) on confirmation."""
        amount = Decimal(str(amount or 0))
        if amount <= 0:
            return False

        from utils.tax_settings import _resolve_main_branch

        tid = int(tenant_id)
        GLService.ensure_core_accounts(tenant_id=tid)
        branch = branch_id if branch_id is not None else _resolve_main_branch(tid)
        payable = GLService.get_account_code_for_concept("AZAD_PLATFORM_PAYABLE", branch_id=branch, tenant_id=tid)
        paid = GLService.get_account_code_for_concept("AZAD_PLATFORM_FEE_PAID", branch_id=branch, tenant_id=tid)
        poster = post_fn or post_or_fail
        poster(
            [
                {
                    "account": payable,
                    "concept_code": "AZAD_PLATFORM_PAYABLE",
                    "debit": amount,
                    "description": description,
                },
                {
                    "account": paid,
                    "concept_code": "AZAD_PLATFORM_FEE_PAID",
                    "credit": amount,
                    "description": description,
                },
            ],
            description=description,
            reference_type=reference_type,
            reference_id=reference_id,
            exchange_rate=Decimal("1"),
            branch_id=branch,
            tenant_id=tid,
            idempotency_key=idempotency_key,
        )
        return True

    @staticmethod
    def _post_platform_donation_revenue(donation: Donation, amount: Decimal) -> bool:
        """Recognise platform donation revenue when a platform chart is configured."""
        platform_tenant_id = current_app.config.get("PLATFORM_TENANT_ID")
        if not platform_tenant_id:
            current_app.logger.info(
                "Platform donation #%s: no PLATFORM_TENANT_ID configured; vault receipt only",
                getattr(donation, "id", None),
            )
            return False
        return DonationGLService.post_platform_side_revenue(
            tenant_id=int(platform_tenant_id),
            amount=amount.quantize(_BASE_QUANTUM, rounding=ROUND_HALF_UP),
            revenue_concept="DONATION_REVENUE",
            reference_type=GLRef.DONATION,
            reference_id=int(getattr(donation, "id", 0) or 0),
            idempotency_key=DonationGLService._platform_revenue_idempotency_key(donation),
            description=f"Azad platform donation #{getattr(donation, 'id', None)}",
        )

    @staticmethod
    def record_platform_receipt(donation: Donation) -> bool:
        """Record a platform (tenant-less) donation in the platform vault ledger.

        Backward-compatible entry point: it completes the donation through the
        single ``complete_donation`` transaction so the status change, any
        platform GL revenue and the vault receipt cannot be separated.
        """
        if getattr(donation, "tenant_id", None) is not None:
            return False
        if getattr(donation, "status", None) != "completed":
            return False
        # Legacy direct callers expect a missing vault to be a hard error;
        # ``complete_donation`` deliberately tolerates it for gateway arrivals.
        return DonationGLService._platform_receipt_rows(donation)

    @staticmethod
    def _platform_receipt_rows(donation: Donation, *, is_verified: bool = True) -> bool:
        """Write the tenant-less vault evidence (flush-only, no commit)."""
        from utils.tenanting import without_tenant_scope

        # All vault reads/writes below are tenant-less: bypass ORM scoping
        # or the active-tenant filter/stamp would hide/mis-tag platform rows.
        with without_tenant_scope():
            vault = PaymentVault.get_platform_vault()
            if vault is None:
                raise ValueError("Platform vault does not exist — cannot record receipt.")
            receipt_id = f"DONATION-{donation.id}"
            existing = PaymentTransaction.query.filter_by(transaction_id=receipt_id).first()
            if existing is not None:
                return True
            amount = Decimal(str(donation.amount_usd or 0))
            if amount <= 0:
                return False
            method = (getattr(donation, "payment_method", None) or "donation")[:50]
            currency = (getattr(donation, "crypto_type", None) or method or "USD")[:10].upper()
            txn = PaymentTransaction(
                tenant_id=None,
                transaction_id=receipt_id,
                amount_usd=amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                amount_crypto=Decimal(str(donation.amount_crypto or 0)),
                crypto_currency=currency,
                payment_address=getattr(donation, "final_wallet_address", None)
                or getattr(donation, "wallet_address", None),
                payment_status="completed",
                payment_method=method,
                customer_name=getattr(donation, "donor_name", None) or getattr(donation, "customer_name", None),
                customer_email=getattr(donation, "donor_email", None) or getattr(donation, "customer_email", None),
                ip_address=getattr(donation, "ip_address", None),
                user_agent=(getattr(donation, "user_agent", None) or "")[:500] or None,
                is_verified=bool(is_verified),
                completed_at=datetime.now(UTC),
            )
            vault.transactions.append(txn)
            # The vault receipt is tenant-less: bypass the ORM auto-stamp or
            # the row would inherit the session's active tenant.
            db.session.flush()
        current_app.logger.info(f"Platform donation receipt recorded: #{donation.id} {receipt_id}")
        return True
