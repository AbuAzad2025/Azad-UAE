"""Coverage boost for services/donation_gl_service.py.

Real branch tests for the completion guards, vault-account validation, the
platform-side posting helpers (including their post_fn injection seam) and the
vault-receipt idempotency path. All patches are at the service boundary.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.donation_gl_service import DonationGLService


def _donation(**kw):
    base = {
        "id": 501,
        "tenant_id": 7,
        "amount_usd": Decimal("25"),
        "status": "completed",
        "completed_at": None,
        "gl_posted": False,
        "payment_method": "card",
        "donor_name": "Donor",
        "customer_name": None,
        "amount_crypto": Decimal("0"),
        "crypto_type": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


class TestCompletionGuards:
    def test_none_donation_returns_false(self, app):
        with app.app_context():
            assert DonationGLService.complete_donation(None) is False

    @pytest.mark.parametrize("amount", [Decimal("0"), Decimal("-5"), None])
    def test_non_positive_amount_is_ignored(self, app, amount):
        donation = _donation(amount_usd=amount)
        with app.app_context():
            assert DonationGLService.complete_donation(donation) is False
        assert donation.status == "completed"  # untouched — no completion happened

    def test_tenant_donation_already_posted_repairs_stale_status(self, app, mocker):
        donation = _donation(gl_posted=True, status="pending")
        post = mocker.patch("services.donation_gl_service.DonationGLService._post_completed_donation_rows")
        with app.app_context():
            assert DonationGLService.complete_donation(donation, source="webhook") is True
        assert donation.status == "completed"
        assert donation.completed_at is not None
        post.assert_not_called()

    def test_completed_at_is_not_overwritten(self, app, mocker):
        from datetime import UTC, datetime

        stamp = datetime(2020, 1, 1, tzinfo=UTC)
        donation = _donation(tenant_id=None, completed_at=stamp)
        mocker.patch("services.donation_gl_service.DonationGLService._post_platform_donation_revenue")
        mocker.patch("services.donation_gl_service.DonationGLService._platform_receipt_rows")
        with app.app_context():
            DonationGLService.complete_donation(donation, source="webhook")
        assert donation.completed_at == stamp


class TestVaultAccountValidation:
    @pytest.fixture(autouse=True)
    def default_liquidity(self, mocker):
        # The base chart's default liquidity account is branch-scoped; these
        # tests exercise validation, not branch resolution, so pin the resolver.
        mocker.patch(
            "services.donation_gl_service.GLService.get_default_liquidity_account",
            return_value="1120",
        )

    def test_credit_account_must_be_a_postable_revenue_account(
        self, db_session, sample_tenant, sample_gl_accounts, mocker
    ):
        # A cash/asset code supplied as the credit leg must be refused rather
        # than capitalising a donation as an expense.
        vault = SimpleNamespace(donation_debit_account=None, donation_credit_account="1110")
        with pytest.raises(ValueError, match="not a postable revenue account"):
            DonationGLService._vault_accounts(vault, sample_tenant.id)

    def test_header_credit_account_is_refused(self, db_session, sample_tenant, sample_gl_accounts):
        from models import GLAccount

        header = GLAccount.query.filter_by(tenant_id=sample_tenant.id, is_header=True).first()
        assert header is not None
        vault = SimpleNamespace(donation_debit_account=None, donation_credit_account=header.code)
        with pytest.raises(ValueError, match="not a postable revenue account"):
            DonationGLService._vault_accounts(vault, sample_tenant.id)

    def test_explicit_valid_revenue_credit_is_kept(self, db_session, sample_tenant, sample_gl_accounts):
        from models import GLAccount

        revenue = GLAccount.query.filter_by(
            tenant_id=sample_tenant.id, code="4500", is_active=True, is_header=False
        ).first()
        assert revenue is not None
        vault = SimpleNamespace(donation_debit_account=None, donation_credit_account="4500")
        debit, credit = DonationGLService._vault_accounts(vault, sample_tenant.id)
        assert credit == "4500"
        assert debit

    def test_debit_header_falls_back_to_liquidity_kind(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        from models import GLAccount

        header = GLAccount.query.filter_by(tenant_id=sample_tenant.id, is_header=True).first()
        resolve = mocker.patch(
            "services.donation_gl_service.GLService.get_default_liquidity_account",
            return_value="1120",
        )
        vault = SimpleNamespace(donation_debit_account=header.code, donation_credit_account="4500")
        debit, _credit = DonationGLService._vault_accounts(vault, sample_tenant.id)
        assert debit == "1120"
        resolve.assert_called_once()


class TestPlatformSideRevenue:
    def test_none_tenant_and_non_positive_amount_short_circuit(self, app):
        with app.app_context():
            assert (
                DonationGLService.post_platform_side_revenue(
                    tenant_id=None,
                    amount=Decimal("10"),
                    revenue_concept="DONATION_REVENUE",
                    reference_type="DONATION",
                    reference_id=1,
                    idempotency_key="k",
                    description="d",
                )
                is False
            )
            assert (
                DonationGLService.post_platform_side_revenue(
                    tenant_id=5,
                    amount=Decimal("0"),
                    revenue_concept="DONATION_REVENUE",
                    reference_type="DONATION",
                    reference_id=1,
                    idempotency_key="k",
                    description="d",
                )
                is False
            )

    def test_posts_ar_and_revenue_with_explicit_branch(self, app, mocker):
        ensure = mocker.patch("services.donation_gl_service.GLService.ensure_core_accounts")
        concept = mocker.patch(
            "services.donation_gl_service.GLService.get_account_code_for_concept",
            side_effect=["1130", "4500"],
        )
        main_branch = mocker.patch("utils.tax_settings._resolve_main_branch", return_value=9)
        poster = MagicMock()

        with app.app_context():
            assert (
                DonationGLService.post_platform_side_revenue(
                    tenant_id=5,
                    amount=Decimal("12.50"),
                    revenue_concept="PLATFORM_FEE_REVENUE",
                    reference_type="DONATION",
                    reference_id=77,
                    idempotency_key="key-77",
                    description="fee",
                    branch_id=3,
                    post_fn=poster,
                )
                is True
            )

        ensure.assert_called_once_with(tenant_id=5)
        main_branch.assert_not_called()  # explicit branch wins
        lines = poster.call_args[0][0]
        assert lines[0]["account"] == "1130" and lines[0]["debit"] == Decimal("12.50")
        assert lines[1]["account"] == "4500" and lines[1]["credit"] == Decimal("12.50")
        assert poster.call_args.kwargs["branch_id"] == 3
        assert poster.call_args.kwargs["idempotency_key"] == "key-77"
        assert concept.call_count == 2

    def test_resolves_main_branch_when_not_supplied(self, app, mocker):
        mocker.patch("services.donation_gl_service.GLService.ensure_core_accounts")
        mocker.patch(
            "services.donation_gl_service.GLService.get_account_code_for_concept",
            side_effect=["1130", "4500"],
        )
        main_branch = mocker.patch("utils.tax_settings._resolve_main_branch", return_value=4)
        poster = MagicMock()

        with app.app_context():
            DonationGLService.post_platform_side_revenue(
                tenant_id=5,
                amount=Decimal("1"),
                revenue_concept="DONATION_REVENUE",
                reference_type="DONATION",
                reference_id=1,
                idempotency_key="k",
                description="d",
                post_fn=poster,
            )
        main_branch.assert_called_once_with(5)
        assert poster.call_args.kwargs["branch_id"] == 4


class TestPlatformPayableTransfer:
    def test_non_positive_amount_short_circuits(self, app):
        with app.app_context():
            assert (
                DonationGLService.post_platform_payable_transfer(
                    tenant_id=5,
                    amount=Decimal("0"),
                    reference_type="FEE",
                    reference_id=1,
                    idempotency_key="k",
                    description="d",
                )
                is False
            )

    def test_posts_payable_and_fee_paid(self, app, mocker):
        mocker.patch("services.donation_gl_service.GLService.ensure_core_accounts")
        mocker.patch(
            "services.donation_gl_service.GLService.get_account_code_for_concept",
            side_effect=["2180", "2182"],
        )
        mocker.patch("utils.tax_settings._resolve_main_branch", return_value=2)
        poster = MagicMock()

        with app.app_context():
            assert (
                DonationGLService.post_platform_payable_transfer(
                    tenant_id=5,
                    amount=Decimal("9.25"),
                    reference_type="FEE",
                    reference_id=12,
                    idempotency_key="fee-12",
                    description="transfer",
                    post_fn=poster,
                )
                is True
            )

        lines = poster.call_args[0][0]
        assert [line["concept_code"] for line in lines] == [
            "AZAD_PLATFORM_PAYABLE",
            "AZAD_PLATFORM_FEE_PAID",
        ]
        assert lines[0]["debit"] == lines[1]["credit"] == Decimal("9.25")
        assert poster.call_args.kwargs["branch_id"] == 2


class TestPlatformDonationRevenue:
    def test_no_platform_tenant_id_skips_revenue(self, app, mocker):
        original = app.config.pop("PLATFORM_TENANT_ID", None)
        post = mocker.patch("services.donation_gl_service.DonationGLService.post_platform_side_revenue")
        from flask import current_app

        try:
            with app.app_context():
                assert current_app.config.get("PLATFORM_TENANT_ID") is None
                assert DonationGLService._post_platform_donation_revenue(_donation(), Decimal("25")) is False
            post.assert_not_called()
        finally:
            if original is not None:
                app.config["PLATFORM_TENANT_ID"] = original

    def test_configured_platform_tenant_posts_quantized_revenue(self, app, mocker):
        original = app.config.get("PLATFORM_TENANT_ID")
        app.config["PLATFORM_TENANT_ID"] = 3
        post = mocker.patch("services.donation_gl_service.DonationGLService.post_platform_side_revenue")
        post.return_value = True
        with app.app_context():
            assert DonationGLService._post_platform_donation_revenue(_donation(id=88), Decimal("25")) is True
        kwargs = post.call_args.kwargs
        assert kwargs["tenant_id"] == 3
        assert kwargs["amount"] == Decimal("25.000")
        assert kwargs["revenue_concept"] == "DONATION_REVENUE"
        assert kwargs["reference_id"] == 88
        assert kwargs["idempotency_key"] == "platform-donation-revenue:88"
        if original is None:
            app.config.pop("PLATFORM_TENANT_ID", None)
        else:
            app.config["PLATFORM_TENANT_ID"] = original


class TestPlatformReceiptRows:
    def test_existing_receipt_is_idempotent(self, app, mocker):
        vault = MagicMock()
        txn_model = MagicMock()
        txn_model.query.filter_by.return_value.first.return_value = MagicMock()
        mocker.patch("models.payment_vault.PaymentVault.get_platform_vault", return_value=vault)
        mocker.patch("services.donation_gl_service.PaymentTransaction", txn_model)

        with app.app_context():
            assert DonationGLService._platform_receipt_rows(_donation(id=99)) is True
        vault.transactions.append.assert_not_called()

    def test_missing_platform_vault_raises(self, app, mocker):
        mocker.patch("models.payment_vault.PaymentVault.get_platform_vault", return_value=None)
        with app.app_context(), pytest.raises(ValueError, match="Platform vault does not exist"):
            DonationGLService._platform_receipt_rows(_donation(id=100))

    def test_other_receipt_errors_propagate(self, app, mocker):
        donation = _donation(tenant_id=None)
        mocker.patch.object(DonationGLService, "_post_platform_donation_revenue")
        mocker.patch.object(
            DonationGLService,
            "_platform_receipt_rows",
            side_effect=ValueError("unrelated evidence error"),
        )
        # complete_donation tolerates only the missing-vault ValueError;
        # every other evidence failure must abort the completion.
        with app.app_context(), pytest.raises(ValueError, match="unrelated evidence error"):
            DonationGLService.complete_donation(donation, source="webhook")


class TestRemainingCompletionGuards:
    def test_already_posted_completed_status_needs_no_repair(self, app, mocker):
        donation = _donation(gl_posted=True, status="completed", completed_at=datetime(2020, 1, 1, tzinfo=UTC))
        post = mocker.patch("services.donation_gl_service.DonationGLService._post_completed_donation_rows")
        with app.app_context():
            assert DonationGLService.complete_donation(donation, source="webhook") is True
        assert donation.completed_at == datetime(2020, 1, 1, tzinfo=UTC)
        post.assert_not_called()

    def test_tenant_completion_without_postable_rate_still_completes(self, app, mocker):
        donation = _donation(tenant_id=7)
        mocker.patch.object(
            DonationGLService,
            "_post_completed_donation_rows",
            return_value=False,
        )
        with app.app_context():
            assert DonationGLService.complete_donation(donation, source="webhook") is True
        assert donation.status == "completed"

    def test_post_rows_short_circuits_when_already_posted(self, app):
        donation = _donation(gl_posted=True)
        with app.app_context():
            assert DonationGLService._post_completed_donation_rows(donation, idempotency_key="k") is True
