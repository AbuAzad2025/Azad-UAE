"""
SaaS Provisioning Service — activates a purchased package onto a tenant.
"""

from __future__ import annotations

import calendar
import logging
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

from flask_babel import gettext

from extensions import db
from utils.db_safety import atomic_transaction

logger = logging.getLogger(__name__)

_VALID_DURATIONS = frozenset({"monthly", "annual", "trial", "lifetime"})


def _as_utc(value):
    """Compare naive legacy timestamps with UTC ones without shifting the date."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _calendar_months_after(start: datetime, months: int) -> datetime:
    """Add calendar months (clamped to the last day of the target month)."""
    year = start.year + (start.month - 1 + months) // 12
    month = (start.month - 1 + months) % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return start.replace(year=year, month=month, day=day)


def _purchase_duration(purchase) -> str | None:
    """Carry the buyer's chosen duration into provisioning."""
    details = getattr(purchase, "payment_details", None) or {}
    duration = details.get("duration_type") or getattr(purchase, "duration_type", None)
    if not duration:
        return None
    duration = str(duration).strip().lower()
    aliases = {"year": "annual", "yearly": "annual", "month": "monthly", "perpetual": "lifetime"}
    duration = aliases.get(duration, duration)
    return duration if duration in _VALID_DURATIONS else None


# ── Standard commercial package tiers (single source of truth) ──
# -1 means "unlimited". Ids/slugs are stable; seed_packages() is idempotent.
DEFAULT_PACKAGES: tuple[dict, ...] = (
    {
        "slug": "basic",
        "name_ar": gettext("الباقة الأساسية"),
        "name_en": "Basic",
        "icon": "📦",
        "price": "299.000",
        "description_ar": gettext("بداية مثالية للمنشآت الصغيرة — نقاط بيع وفواتير وتقارير أساسية."),
        "description_en": "Starter tier for small businesses — core POS, invoicing and basic reports.",
        "features": [gettext("نقاط بيع أساسية"), gettext("فواتير"), gettext("تقارير أساسية")],
        "tier_level": 10,
        "max_users": 2,
        "max_branches": 1,
        "max_warehouses": 1,
        "max_products": 500,
        "max_customers": 300,
        "max_suppliers": 100,
        "max_storage_mb": 512,
        "max_invoices_per_month": 100,
        "max_sales_per_month": 300,
        "has_pos": True,
        "has_ai": False,
        "has_advanced_reports": False,
        "has_customization": False,
        "enable_payroll": False,
        "enable_expenses": True,
        "enable_cheques": True,
        "enable_reports": True,
        "enable_ai": False,
        "enable_store": False,
        "enable_gl": True,
        "enable_api": False,
        "enable_maintenance": False,
        "enable_partners": False,
        "enable_campaigns": False,
        "enable_warranty_tracking": False,
        "enable_fixed_assets": False,
        "enable_shipments": True,
        "allow_custom_integrations": False,
        "sort_order": 10,
    },
    {
        "slug": "pro",
        "name_ar": gettext("الباقة الاحترافية"),
        "name_en": "Pro",
        "icon": "🚀",
        "price": "799.000",
        "description_ar": gettext("للمنشآت المتوسطة — رواتب وتقارير متقدمة وسعة أوسع."),
        "description_en": "For growing SMEs — payroll, advanced reports and wider capacity.",
        "features": [gettext("كل ميزات الأساسية"), gettext("رواتب"), gettext("تقارير متقدمة"), "POS متقدم"],
        "is_featured": True,
        "badge_text": gettext("الأكثر شعبية"),
        "tier_level": 20,
        "max_users": 10,
        "max_branches": 3,
        "max_warehouses": 3,
        "max_products": 5000,
        "max_customers": 3000,
        "max_suppliers": 1000,
        "max_storage_mb": 5120,
        "max_invoices_per_month": 1000,
        "max_sales_per_month": 3000,
        "has_pos": True,
        "has_ai": False,
        "has_advanced_reports": True,
        "has_customization": False,
        "enable_payroll": True,
        "enable_expenses": True,
        "enable_cheques": True,
        "enable_reports": True,
        "enable_ai": False,
        "enable_store": False,
        "enable_gl": True,
        "enable_api": False,
        "enable_maintenance": True,
        "enable_partners": True,
        "enable_campaigns": True,
        "enable_warranty_tracking": True,
        "enable_fixed_assets": True,
        "enable_shipments": True,
        "allow_custom_integrations": False,
        "sort_order": 20,
    },
    {
        "slug": "enterprise",
        "name_ar": gettext("باقة المؤسسات"),
        "name_en": "Enterprise",
        "icon": "👑",
        "price": "1999.000",
        "description_ar": gettext("بلا حدود — كل الميزات والذكاء الاصطناعي والمتجر والتكاملات."),
        "description_en": "Unlimited — every feature including AI, store and integrations.",
        "features": [
            gettext("كل الميزات"),
            gettext("ذكاء اصطناعي"),
            gettext("متجر إلكتروني"),
            "API",
            gettext("دعم أولوية"),
        ],
        "tier_level": 30,
        "max_users": -1,
        "max_branches": -1,
        "max_warehouses": -1,
        "max_products": -1,
        "max_customers": -1,
        "max_suppliers": -1,
        "max_storage_mb": -1,
        "max_invoices_per_month": -1,
        "max_sales_per_month": -1,
        "has_pos": True,
        "has_ai": True,
        "has_whatsapp": True,
        "has_advanced_reports": True,
        "has_customization": True,
        "has_training": True,
        "has_priority_support": True,
        "enable_payroll": True,
        "enable_expenses": True,
        "enable_cheques": True,
        "enable_reports": True,
        "enable_ai": True,
        "enable_store": True,
        "enable_gl": True,
        "enable_api": True,
        "enable_maintenance": True,
        "enable_partners": True,
        "enable_campaigns": True,
        "enable_warranty_tracking": True,
        "enable_fixed_assets": True,
        "enable_shipments": True,
        "allow_custom_integrations": True,
        "sort_order": 30,
    },
)


def seed_packages() -> dict:
    """Insert the standard commercial package tiers by slug — never update.

    An owner-edited package is a price/limit decision, not seed data. Upserting
    on every boot silently reset those edits, so existing slugs are left
    untouched. Returns {"created": [...], "updated": []} slug lists.
    """
    from models.package import Package

    created: list[str] = []
    unchanged: list[str] = []
    with atomic_transaction("seed_packages"):
        for spec in DEFAULT_PACKAGES:
            if Package.query.filter_by(slug=spec["slug"]).first() is not None:
                # Report it for compatibility, but never write to an
                # owner-edited tier on a repeat run.
                unchanged.append(spec["slug"])
                continue
            pkg = Package(slug=spec["slug"])
            for key, value in spec.items():
                if key == "price":
                    from decimal import Decimal

                    value = Decimal(str(value))
                setattr(pkg, key, value)
            pkg.is_active = True
            db.session.add(pkg)
            created.append(spec["slug"])
        db.session.flush()
    logger.info("seed_packages: created=%s (existing packages untouched)", created)
    return {"created": created, "updated": unchanged}


class SaaSProvisioningError(Exception):
    """Raised when provisioning a purchased package fails."""


class SaaSProvisioningService:
    @staticmethod
    def activate_purchased_package(
        tenant_id: int,
        package_id: int,
        duration_type: str = "monthly",
        *,
        purchase_id: int | None = None,
        require_purchase: bool = False,
        owner_override: bool = False,
        commit: bool = False,
    ) -> dict:
        """Activate a package onto a tenant.

        ``purchase_id`` / ``require_purchase`` prove ownership of the tenant
        and package; a gateway-verified status is additionally required unless
        ``owner_override`` is passed by an owner acting through a route.

        Flush-only by default: the caller (route, webhook or scheduler) owns the
        commit boundary. A standalone caller may pass ``commit=True`` to get
        exactly one boundary around this activation.
        """
        from models.package import Package, PackagePurchase
        from models.tenant import Tenant

        tenant = db.session.get(Tenant, tenant_id)
        if not tenant:
            raise SaaSProvisioningError(f"Tenant {tenant_id} not found")

        package = db.session.get(Package, package_id)
        if not package or not package.is_active:
            raise SaaSProvisioningError(f"Package {package_id} not found or inactive")

        # A webhook/API caller may name any tenant id. Provisioning a package
        # for that tenant is only safe when a purchase row actually links the
        # two. Owner-driven plan changes pass neither flag (an owner may set a
        # plan directly), but they must never be used as a webhook shortcut.
        purchase = None
        if purchase_id is not None:
            purchase = db.session.get(PackagePurchase, int(purchase_id))
            if (
                purchase is None
                or int(purchase.tenant_id or 0) != int(tenant_id)
                or int(purchase.package_id or 0) != int(package_id)
            ):
                raise SaaSProvisioningError("Purchase does not belong to this tenant and package")
        elif require_purchase:
            purchase = PackagePurchase.query.filter_by(
                tenant_id=int(tenant_id),
                package_id=int(package_id),
            ).first()
            if purchase is None:
                raise SaaSProvisioningError("No purchase belongs to this tenant and package")

        # A purchase link alone proves ownership, not payment. The gateway
        # path stamps a signed status before calling us; an owner may bypass
        # that guard explicitly from the owner panel.
        if purchase is not None and not owner_override:
            from services.auto_approval_service import has_verified_gateway_payment

            if not has_verified_gateway_payment(purchase):
                from models.donation import Donation

                linked = Donation.query.filter(
                    Donation.transaction_type == "purchase",
                    Donation.customer_email == getattr(purchase, "customer_email", None),
                    Donation.package == getattr(package, "slug", None),
                ).first()
                if linked is None or not has_verified_gateway_payment(linked):
                    raise SaaSProvisioningError("Purchase has no verified gateway payment")

        carried_duration = _purchase_duration(purchase) if purchase is not None else None
        if carried_duration:
            duration_type = carried_duration
        duration_type = str(duration_type or "monthly").strip().lower()
        aliases = {"year": "annual", "yearly": "annual", "month": "monthly", "perpetual": "lifetime"}
        duration_type = aliases.get(duration_type, duration_type)
        if duration_type not in _VALID_DURATIONS:
            duration_type = "monthly"

        now = datetime.now(UTC)
        # Renewals extend the current term rather than restarting the clock:
        # buying another month a week before expiry must not lose that week.
        current_end = _as_utc(getattr(tenant, "subscription_end", None))
        start = max(now, current_end) if current_end and current_end > now else now

        if duration_type == "lifetime":
            subscription_end = None
            is_trial = False
        elif duration_type == "annual":
            subscription_end = _calendar_months_after(start, 12)
            is_trial = False
        elif duration_type == "trial":
            subscription_end = start + timedelta(days=7)
            is_trial = True
        else:
            subscription_end = _calendar_months_after(start, 1)
            is_trial = False

        tenant.subscription_plan = package.slug
        tenant.subscription_plan_duration = duration_type
        tenant.subscription_start = start
        tenant.subscription_end = subscription_end
        tenant.is_trial = is_trial

        package.apply_to_tenant(tenant)

        # Default: flush only. The caller owns the boundary, so activation can
        # never commit half of a larger operation. ``commit=True`` is the
        # standalone entry point and opens exactly one boundary here.
        with atomic_transaction("saas_provisioning_activate") if commit else nullcontext():
            db.session.flush()

        logger.info(
            "Tenant %s activated with package %s (duration=%s, end=%s, trial=%s)",
            tenant_id,
            package.slug,
            duration_type,
            subscription_end,
            is_trial,
        )

        return {
            "tenant_id": tenant.id,
            "package_id": package.id,
            "package_slug": package.slug,
            "subscription_plan": tenant.subscription_plan,
            "subscription_plan_duration": tenant.subscription_plan_duration,
            "is_trial": tenant.is_trial,
            "subscription_start": (tenant.subscription_start.isoformat() if tenant.subscription_start else None),
            "subscription_end": (tenant.subscription_end.isoformat() if tenant.subscription_end else None),
            "package_snapshot": {
                "tier_level": package.tier_level,
                "has_whatsapp": bool(package.has_whatsapp),
                "has_training": bool(package.has_training),
                "has_priority_support": bool(package.has_priority_support),
            },
        }

    @staticmethod
    def sync_tenant_package_flags(tenant_id: int, *, commit: bool = False) -> list[str]:
        """Backfill a tenant's module flags *and limits* from its active Package.

        Safe for existing tenants: only columns with a real package counterpart
        are touched, and the flag the owner can override per tenant
        (allow_custom_integrations) is deliberately skipped. Idempotent.

        Flush-only by default; pass ``commit=True`` only when this is the
        standalone entry point (exactly one boundary is then opened here).
        """
        from models.package import TENANT_FLAG_COLUMNS, TENANT_LIMIT_COLUMNS, Package
        from models.tenant import Tenant

        tenant = db.session.get(Tenant, int(tenant_id))
        if tenant is None:
            raise SaaSProvisioningError(f"Tenant {tenant_id} not found")
        package = Package.query.filter_by(slug=(tenant.subscription_plan or "").lower(), is_active=True).first()
        if package is None:
            return []

        changed: list[str] = []
        for col in TENANT_FLAG_COLUMNS + TENANT_LIMIT_COLUMNS:
            if col == "allow_custom_integrations":
                continue  # per-tenant override exists in the owner panel
            value = getattr(package, col, None)
            if value is None:
                continue
            current = getattr(tenant, col, None)
            if col in TENANT_LIMIT_COLUMNS:
                differs = int(current) != int(value) if current is not None else True
                value = int(value)
            else:
                value = bool(value)
                differs = bool(current) != value
            if differs:
                setattr(tenant, col, value)
                changed.append(col)
        if changed:
            with atomic_transaction("sync_tenant_package_flags") if commit else nullcontext():
                db.session.flush()
        return changed

    @staticmethod
    def apply_plan_with_template(
        tenant,
        plan: str | None,
        duration: str | None = None,
        is_trial: bool | None = None,
    ) -> bool:
        """Update plan labels; when the plan slug changes to a known active
        Package, apply that package's limits/flags template onto the tenant.

        Manual overrides survive a re-select of the *same* plan (no slug
        change → no template re-application). Caller wraps in an atomic
        transaction. Returns True when a package template was applied.
        """
        from models.package import TENANT_FLAG_COLUMNS, TENANT_LIMIT_COLUMNS, Package

        if duration is not None:
            duration = str(duration).strip().lower()
            duration = {"year": "annual", "yearly": "annual", "month": "monthly", "perpetual": "lifetime"}.get(
                duration, duration
            )
            if duration not in _VALID_DURATIONS:
                raise SaaSProvisioningError(f"Invalid subscription duration: {duration}")
        if isinstance(is_trial, str):
            is_trial = is_trial.strip().lower() in {"1", "true", "on", "yes"}

        old_slug = (tenant.subscription_plan or "").lower()
        plan_changed = plan is not None and plan != old_slug
        # A manual override is a value that differs from the *old* package's
        # template. Snapshot those before applying the new plan, then put them
        # back: a plan change replaces the template, never the owner's explicit
        # per-tenant decisions (and needs no provenance column).
        overrides: dict[str, object] = {}
        if plan_changed:
            old_package = Package.query.filter_by(slug=old_slug, is_active=True).first()
            if old_package is not None:
                for col in TENANT_LIMIT_COLUMNS + TENANT_FLAG_COLUMNS + ("enable_pos",):
                    template = getattr(old_package, col, None)
                    current = getattr(tenant, col, None)
                    if template is None or current is None:
                        continue
                    if col in TENANT_FLAG_COLUMNS or col == "enable_pos":
                        differs = bool(current) != bool(template)
                    else:
                        differs = int(current) != int(template)
                    if differs:
                        overrides[col] = current
        tenant.apply_subscription_plan(plan, duration, is_trial)
        if not plan_changed:
            return False
        package = Package.query.filter_by(slug=plan, is_active=True).first()
        if package is None:
            return False
        package.apply_to_tenant(tenant)
        for col, value in overrides.items():
            setattr(tenant, col, value)
        logger.info("Tenant %s plan changed to %s — package template applied", tenant.id, plan)
        return True

    @staticmethod
    def activate_demo_tenant(tenant_id: int, *, commit: bool = False) -> dict:
        """Activate the demo package; flush-only unless ``commit=True``."""
        from models.package import Package

        demo = Package.query.filter_by(slug="demo", is_active=True).first()
        if not demo:
            raise SaaSProvisioningError(
                "Demo package not found. Create a Package with slug='demo', "
                "max_users=1, max_branches=1 before activating demo tenants."
            )
        return SaaSProvisioningService.activate_purchased_package(
            tenant_id=tenant_id,
            package_id=demo.id,
            duration_type="trial",
            commit=commit,
        )

    @staticmethod
    def is_demo_tenant(tenant) -> bool:
        return getattr(tenant, "is_trial", False) and getattr(tenant, "subscription_plan", "") == "demo"

    @staticmethod
    def list_active_packages():
        """Public pricing catalog — active packages in display order."""
        from models.package import Package

        return Package.query.filter_by(is_active=True).order_by(Package.sort_order).all()
