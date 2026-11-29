"""Coverage boost for services/saas_provisioning_service.py.

Real branch tests for the date/duration helpers, purchase-ownership and
gateway-evidence guards, renewal math, plan-sync fallbacks and the commit
boundary. DB-backed where the ORM is the subject; patched only at boundaries.
"""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.saas_provisioning_service import (
    SaaSProvisioningError,
    SaaSProvisioningService,
    _as_utc,
    _calendar_months_after,
    _purchase_duration,
)


@pytest.fixture
def boost_package(db_session):
    from models.package import Package

    unique = str(uuid.uuid4())[:8]
    package = Package(
        name_ar="باقة اختبار",
        name_en=f"Boost Package {unique}",
        slug=f"boost-pkg-{unique}",
        price=Decimal("99.000"),
        is_active=True,
        sort_order=5,
        max_users=7,
        max_branches=4,
        max_products=321,
        has_pos=True,
        has_whatsapp=True,
        enable_ai=True,
        enable_store=True,
    )
    db_session.add(package)
    db_session.commit()
    return package


@pytest.fixture
def boost_purchase(db_session, sample_tenant, boost_package):
    from models.package import PackagePurchase

    purchase = PackagePurchase(
        tenant_id=sample_tenant.id,
        package_id=boost_package.id,
        customer_name="Buyer",
        customer_email=f"buyer-{uuid.uuid4().hex[:6]}@test.com",
        payment_method="card",
        payment_status="completed",
        amount_paid=Decimal("99.000"),
        transaction_id="gw-boost-1",
        payment_details={"gateway_status": "finished", "duration_type": "annual"},
    )
    db_session.add(purchase)
    db_session.commit()
    return purchase


# ── Pure helpers ──────────────────────────────────────────────────────────


class TestDateAndDurationHelpers:
    def test_as_utc_handles_naive_aware_and_non_datetime(self):
        naive = datetime(2026, 1, 15, 10, 0, 0)
        assert _as_utc(naive) == naive.replace(tzinfo=UTC)
        aware = datetime(2026, 1, 15, 10, 0, 0, tzinfo=UTC)
        assert _as_utc(aware) == aware
        assert _as_utc("2026-01-15") is None
        assert _as_utc(None) is None

    def test_calendar_months_clamps_to_last_day(self):
        start = datetime(2026, 1, 31, 9, 0, tzinfo=UTC)
        assert _calendar_months_after(start, 1) == datetime(2026, 2, 28, 9, 0, tzinfo=UTC)
        assert _calendar_months_after(start, 13) == datetime(2027, 2, 28, 9, 0, tzinfo=UTC)

    @pytest.mark.parametrize(
        "details,attribute,expected",
        [
            ({"duration_type": "year"}, "annual", "annual"),
            ({"duration_type": "YEARLY"}, None, "annual"),
            ({"duration_type": "month"}, None, "monthly"),
            ({"duration_type": "perpetual"}, None, "lifetime"),
            ({"duration_type": "lifetime"}, None, "lifetime"),
            ({"duration_type": "trial"}, None, "trial"),
            ({"duration_type": "nonsense"}, "annual", None),
            ({}, None, None),
            (None, None, None),
        ],
    )
    def test_purchase_duration_aliases_and_validation(self, details, attribute, expected):
        purchase = SimpleNamespace(payment_details=details, duration_type=attribute)
        assert _purchase_duration(purchase) == expected


# ── Activation guards ────────────────────────────────────────────────────


class TestPurchaseOwnershipGuards:
    def test_missing_purchase_row_is_refused(self, db_session, sample_tenant, boost_package):
        with pytest.raises(SaaSProvisioningError, match="does not belong"):
            SaaSProvisioningService.activate_purchased_package(
                sample_tenant.id,
                boost_package.id,
                purchase_id=999999,
            )

    def test_purchase_for_another_tenant_is_refused(self, db_session, boost_package):
        from models import Tenant

        other = Tenant(
            name=f"Other {uuid.uuid4().hex[:6]}",
            name_ar="أخرى",
            slug=f"other-{uuid.uuid4().hex[:6]}",
            email="other@test.local",
            country="AE",
            subscription_plan="basic",
        )
        db_session.add(other)
        db_session.flush()
        from models.package import PackagePurchase

        purchase = PackagePurchase(
            tenant_id=other.id,
            package_id=boost_package.id,
            customer_name="Buyer",
            customer_email="buyer@test.com",
            payment_method="card",
            amount_paid=Decimal("10"),
        )
        db_session.add(purchase)
        db_session.flush()
        with pytest.raises(SaaSProvisioningError, match="does not belong"):
            SaaSProvisioningService.activate_purchased_package(
                1,  # deliberately not the purchase's tenant
                boost_package.id,
                purchase_id=purchase.id,
            )

    def test_require_purchase_without_any_purchase_is_refused(self, db_session, sample_tenant, boost_package):
        with pytest.raises(SaaSProvisioningError, match="No purchase belongs"):
            SaaSProvisioningService.activate_purchased_package(
                sample_tenant.id,
                boost_package.id,
                require_purchase=True,
            )


class TestGatewayEvidenceGuards:
    def test_verified_purchase_activates(self, db_session, sample_tenant, boost_package, boost_purchase):
        result = SaaSProvisioningService.activate_purchased_package(
            sample_tenant.id,
            boost_package.id,
            purchase_id=boost_purchase.id,
        )
        assert result["subscription_plan"] == boost_package.slug
        assert result["subscription_plan_duration"] == "annual"  # carried from payment_details

    def test_unverified_purchase_without_linked_donation_is_refused(
        self, db_session, sample_tenant, boost_package, boost_purchase, mocker
    ):
        boost_purchase.transaction_id = "client-only"
        boost_purchase.gateway_status = "pending"
        db_session.flush()
        mocker.patch(
            "services.auto_approval_service.has_verified_gateway_payment",
            return_value=False,
        )
        with pytest.raises(SaaSProvisioningError, match="no verified gateway payment"):
            SaaSProvisioningService.activate_purchased_package(
                sample_tenant.id,
                boost_package.id,
                purchase_id=boost_purchase.id,
            )

    def test_unverified_purchase_with_verified_linked_donation_activates(
        self, db_session, sample_tenant, boost_package, boost_purchase, mocker
    ):
        from models.donation import Donation

        donation = Donation(
            tenant_id=sample_tenant.id,
            amount_usd=Decimal("99"),
            payment_method="card",
            status="completed",
            transaction_type="purchase",
            customer_email=boost_purchase.customer_email,
            package=boost_package.slug,
            gateway_transaction_id="gw-linked",
            gateway_status="finished",
        )
        db_session.add(donation)
        db_session.flush()
        # The purchase itself is unverified, but the linked settled donation is.
        mocker.patch(
            "services.auto_approval_service.has_verified_gateway_payment",
            side_effect=[False, True],
        )
        result = SaaSProvisioningService.activate_purchased_package(
            sample_tenant.id,
            boost_package.id,
            purchase_id=boost_purchase.id,
        )
        assert result["package_id"] == boost_package.id

    def test_owner_override_bypasses_gateway_guard(
        self, db_session, sample_tenant, boost_package, boost_purchase, mocker
    ):
        verify = mocker.patch("services.auto_approval_service.has_verified_gateway_payment")
        result = SaaSProvisioningService.activate_purchased_package(
            sample_tenant.id,
            boost_package.id,
            purchase_id=boost_purchase.id,
            owner_override=True,
        )
        assert result["package_id"] == boost_package.id
        verify.assert_not_called()

    def test_require_purchase_finds_existing_purchase(self, db_session, sample_tenant, boost_package, boost_purchase):
        result = SaaSProvisioningService.activate_purchased_package(
            sample_tenant.id,
            boost_package.id,
            require_purchase=True,
        )
        assert result["package_id"] == boost_package.id


# ── Duration / renewal math ──────────────────────────────────────────────


class TestActivationDurations:
    @pytest.mark.parametrize("given,expected", [("year", "annual"), ("perpetual", "lifetime"), ("garbage", "monthly")])
    def test_duration_aliases_and_invalid_fallback(self, db_session, sample_tenant, boost_package, given, expected):
        result = SaaSProvisioningService.activate_purchased_package(
            sample_tenant.id,
            boost_package.id,
            duration_type=given,
        )
        assert result["subscription_plan_duration"] == expected

    def test_renewal_extends_current_term(self, db_session, sample_tenant, boost_package):
        future = datetime.now(UTC) + timedelta(days=10)
        sample_tenant.subscription_end = future
        db_session.flush()
        result = SaaSProvisioningService.activate_purchased_package(
            sample_tenant.id,
            boost_package.id,
            duration_type="trial",
        )
        start = datetime.fromisoformat(result["subscription_start"])
        # The new term starts at the old end, not now — no lost days.
        assert start.replace(tzinfo=UTC) >= future - timedelta(seconds=1)
        assert datetime.fromisoformat(result["subscription_end"]) - start == timedelta(days=7)

    def test_commit_true_opens_exactly_one_boundary(self, db_session, sample_tenant, boost_package, mocker):
        boundary = mocker.patch(
            "services.saas_provisioning_service.atomic_transaction",
            side_effect=lambda *_a, **_kw: nullcontext(),
        )
        SaaSProvisioningService.activate_purchased_package(
            sample_tenant.id,
            boost_package.id,
            commit=True,
        )
        boundary.assert_called_once_with("saas_provisioning_activate")


# ── Sync / plan template fallbacks ───────────────────────────────────────


class TestSyncFallbacks:
    def test_missing_tenant_raises(self, db_session):
        with pytest.raises(SaaSProvisioningError, match="not found"):
            SaaSProvisioningService.sync_tenant_package_flags(999999)

    def test_no_active_package_returns_empty(self, db_session, sample_tenant):
        sample_tenant.subscription_plan = "no-such-plan"
        db_session.flush()
        assert SaaSProvisioningService.sync_tenant_package_flags(sample_tenant.id) == []

    def test_limit_columns_are_backfilled_as_ints(self, db_session, sample_tenant, boost_package):
        sample_tenant.subscription_plan = boost_package.slug
        sample_tenant.max_users = 1
        sample_tenant.max_products = 1
        db_session.flush()
        changed = SaaSProvisioningService.sync_tenant_package_flags(sample_tenant.id)
        assert "max_users" in changed
        assert "max_products" in changed
        db_session.refresh(sample_tenant)
        assert sample_tenant.max_users == 7
        assert sample_tenant.max_products == 321


class TestApplyPlanTemplateBranches:
    def test_invalid_duration_raises(self, db_session, sample_tenant):
        with pytest.raises(SaaSProvisioningError, match="Invalid subscription duration"):
            SaaSProvisioningService.apply_plan_with_template(sample_tenant, None, "garbage")

    @pytest.mark.parametrize(
        "value,expected",
        [("yes", True), ("TRUE", True), ("on", True), ("false", False), (None, None)],
    )
    def test_is_trial_string_parsing(self, db_session, sample_tenant, value, expected):
        SaaSProvisioningService.apply_plan_with_template(sample_tenant, None, None, value)
        if expected is not None:
            assert sample_tenant.is_trial is expected

    def test_plan_change_preserves_old_manual_overrides(self, db_session, sample_tenant, boost_package):
        # Start on the boost plan, then let the owner override one limit.
        sample_tenant.subscription_plan = boost_package.slug
        sample_tenant.max_users = 99
        sample_tenant.enable_ai = False
        db_session.flush()
        applied = SaaSProvisioningService.apply_plan_with_template(sample_tenant, "unknown-next-plan", None, None)
        assert applied is False  # no active Package for the new slug
        db_session.refresh(sample_tenant)
        # apply_subscription_plan changed the label; no template overwrote the
        # owner's explicit per-tenant values.
        assert sample_tenant.subscription_plan == "unknown-next-plan"
        assert sample_tenant.max_users == 99
        assert sample_tenant.enable_ai is False


class TestDemoAndCatalogHelpers:
    def test_demo_activation_commit_true_opens_one_boundary(self, mocker):
        # Exercise the real helper without inserting a global 'demo' package
        # that would leak into other test modules sharing the database.
        demo = MagicMock()
        demo.id = 4242
        pkg_cls = MagicMock()
        pkg_cls.query.filter_by.return_value.first.return_value = demo
        # The helper imports Package inside its body, so patch the source module.
        mocker.patch("models.package.Package", pkg_cls)
        activate = mocker.patch.object(
            SaaSProvisioningService,
            "activate_purchased_package",
            return_value={"subscription_plan": "demo"},
        )
        boundary = mocker.patch(
            "services.saas_provisioning_service.atomic_transaction",
            side_effect=lambda *_a, **_kw: nullcontext(),
        )
        result = SaaSProvisioningService.activate_demo_tenant(7, commit=True)
        assert result["subscription_plan"] == "demo"
        activate.assert_called_once_with(tenant_id=7, package_id=4242, duration_type="trial", commit=True)
        assert boundary.call_count == 0  # the helper delegates the boundary to activation

    def test_list_active_packages_is_sorted_and_active_only(self, db_session, boost_package):
        from models.package import Package

        inactive = Package(
            name_ar="غير نشط",
            name_en="Inactive",
            slug=f"inactive-{uuid.uuid4().hex[:6]}",
            price=Decimal("1"),
            is_active=False,
            sort_order=1,
        )
        db_session.add(inactive)
        db_session.commit()
        packages = SaaSProvisioningService.list_active_packages()
        slugs = [p.slug for p in packages]
        assert boost_package.slug in slugs
        assert inactive.slug not in slugs
        assert [p.sort_order for p in packages] == sorted(p.sort_order for p in packages)

    def test_plan_change_to_another_active_package_restores_owner_overrides(
        self, db_session, sample_tenant, boost_package
    ):
        from models.package import Package

        target = Package(
            name_ar="باقة جديدة",
            name_en=f"Target {uuid.uuid4().hex[:6]}",
            slug=f"target-{uuid.uuid4().hex[:8]}",
            price=Decimal("150.000"),
            is_active=True,
            max_users=3,
            max_products=10,
        )
        db_session.add(target)
        db_session.commit()

        sample_tenant.subscription_plan = boost_package.slug
        sample_tenant.max_users = 99  # manual override of boost_package.max_users=7
        db_session.flush()

        applied = SaaSProvisioningService.apply_plan_with_template(sample_tenant, target.slug, None, None)
        assert applied is True
        db_session.refresh(sample_tenant)
        assert sample_tenant.subscription_plan == target.slug
        # The new template is applied first, then the owner's override is put
        # back — a plan change must never silently discard explicit values.
        assert sample_tenant.max_users == 99
        # max_products also differed from the old template, so it is an owner
        # override too and is restored rather than replaced by the new value.
        assert sample_tenant.max_products == 1000
