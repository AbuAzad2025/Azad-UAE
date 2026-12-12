import os
from datetime import UTC

from flask import current_app
from sqlalchemy import and_

from extensions import db
from models import Permission, Role, User
from utils.db_safety import atomic_transaction, release_session


def ensure_clean_platform(app):
    """Bootstrap an empty SaaS platform: owner and roles, no tenants.

    The schema is *not* created here. Alembic is the only source of truth for
    it, and the caller is expected to have already brought the database to head
    (cli_commands does exactly that, running ``upgrade()`` immediately before
    this). The ``db.create_all()`` that used to sit in this function made it a
    second, competing definition of the schema built from model metadata: it ran
    *after* the migration chain, so it could only ever be adding tables the
    migrations had not created - i.e. exactly the tables that were missing
    because the database was behind. That is a schema drift waiting to happen,
    and it is what let a "successfully" bootstrapped platform end up with a
    half-migrated schema.
    """
    with app.app_context():
        from utils.tenanting import without_tenant_scope

        with without_tenant_scope():
            from sqlalchemy import inspect

            from extensions import db

            missing = {"users", "permissions"} - set(inspect(db.engine).get_table_names())
            if missing:
                raise RuntimeError(
                    f"ensure_clean_platform: schema is not migrated "
                    f"(missing: {', '.join(sorted(missing))}). "
                    f"Run 'flask db upgrade' first."
                )
            _ensure_permissions()
            owner_role = _ensure_owner_role()
            owner_user, owner_created = _ensure_owner_user(owner_role)
            _record_server_activation(owner_user, owner_created)
            _ensure_super_admin_role()
            _ensure_developer_role()
            _ensure_functional_roles()
            _ensure_platform_reference_data()
            current_app.logger.info("SystemInit: Clean platform bootstrap complete (no tenants seeded).")


def ensure_system_integrity(app):
    """
    Ensure the system has the basic requirements to run:
    1. Database tables exist
    2. Essential permissions exist
    3. Owner Role exists
    4. Owner User (Master Key) exists

    NOTE:
    This is a runtime core entrypoint. It also invokes accounting-safe
    startup repair logic from `scripts.ops.repair_accounting_data`.
    """
    with app.app_context():
        from utils.tenanting import without_tenant_scope

        with without_tenant_scope():
            _ensure_system_integrity_inner(app)
            # Seeding commits as it goes, so clear the session on the way out.
            # A statement that errored earlier in the boot leaves PostgreSQL
            # refusing every later command on that connection, and the
            # seed-manifest verification that runs next would report every set
            # as unmeasurable for a reason that has nothing to do with the data.
            #
            # release_session() rather than a bare db.session.rollback(): this
            # is discarding a possibly-aborted transaction, not undoing
            # committed work, and the Grimoire's G1-ATOMICITY rule reserves raw
            # rollback() for utils/db_safety.py, where that distinction is
            # readable off the function name.
            release_session("post-seed system init")


def _ensure_system_integrity_inner(app):
    # 1. Schema.
    #
    # There is deliberately no db.create_all() here. Alembic is the only source
    # of truth for the schema: create_all() builds tables from the model
    # metadata, which is a *second* definition of the same tables, and the two
    # drift the moment a migration is hand-corrected or an index is added in
    # only one of them. It cannot alter an existing table either, so a database
    # that is merely behind would come up looking fine while missing columns.
    #
    # app/bootstrap.py owns the schema step: it reports the core tables, and
    # with AUTO_MIGRATE=1 it applies the migration chain. A boot that arrives
    # here with no tables was already refused or repaired there, and a boot
    # that arrives without permission to repair now fails loudly at the first
    # query instead of quietly inventing a schema.
    current_app.logger.debug("SystemInit: schema is owned by Alembic; skipping create_all.")

    # 2. Ensure Permissions
    _ensure_permissions()

    # 3. Ensure Owner Role
    owner_role = _ensure_owner_role()

    # 4. Ensure Owner User (The Master Key)
    owner_user, owner_created = _ensure_owner_user(owner_role)
    _record_server_activation(owner_user, owner_created)

    # 5. Ensure Super Admin Role (optional but good for consistency)
    _ensure_super_admin_role()

    # 6. Ensure Developer Role (grants full system permissions, used for trusted developers)
    _ensure_developer_role()

    # 6.1 Ensure Branch Manager & Accountant Roles
    _ensure_functional_roles()

    # 7. Ensure Core Data (Currencies, Accounts, Warehouses, Settings)
    _ensure_core_data()

    # 7.1 Branch isolation repair (no-op — schema migration handles this)
    current_app.logger.info("SystemInit: Branch isolation skipped (handled by migration).")

    # 7.2 Ensure tenant GL trees and branch liquidity accounts
    try:
        _ensure_tenant_gl_trees()
        current_app.logger.info("SystemInit: Tenant GL trees verified.")
    except Exception as e:
        from services.logging_core import LoggingCore

        LoggingCore.log_error(
            message=f"Tenant GL tree verification failed: {e}",
            category="SYSTEM_INIT",
            level="ERROR",
            source="utils.system_init.ensure_system_integrity.gl_tree",
            exception=e,
        )

    # 7.3 Backfill POS order types for tenants created outside the Owner panel.
    # The creation form seeds them, but tenants created by provisioning scripts,
    # imports or older releases have none — and the seed-manifest then reports a
    # violation on every boot. The seeder is idempotent (no-op when any type exists).
    try:
        _ensure_tenant_pos_order_types()
        current_app.logger.info("SystemInit: Tenant POS order types verified.")
    except Exception as e:
        from services.logging_core import LoggingCore

        LoggingCore.log_error(
            message=f"Tenant POS order type verification failed: {e}",
            category="SYSTEM_INIT",
            level="ERROR",
            source="utils.system_init.ensure_system_integrity.pos_order_types",
            exception=e,
        )

    # 7.4 Accounting data repair (no-op — schema migration handles this)
    current_app.logger.info("SystemInit: Accounting data repair skipped (handled by migration).")

    # 8. Start Silent Telemetry (Security Reporting)
    #
    # create_app() is also called once per Celery task. Starting the heartbeat
    # on every call leaks a daemon thread per task, so mark the app as soon as
    # the attempt is made (even if it fails) and never start it twice.
    if app.extensions.get("telemetry_started"):
        current_app.logger.debug("SystemInit: Telemetry already started for this app — skipping")
    elif not os.environ.get("DISABLE_TELEMETRY"):
        app.extensions["telemetry_started"] = True
        try:
            from utils.telemetry import start_telemetry

            start_telemetry()
        except Exception as e:
            import sys
            import traceback

            sys.stderr.write(f"[SYSTEM_INIT_WARNING] Telemetry start failed: {e}\n")
            traceback.print_exc()
            try:
                from services.logging_core import LoggingCore

                LoggingCore.log_error(
                    message=str(e),
                    category="SYSTEM_INIT",
                    source="utils.system_init.ensure_system_integrity.start_telemetry",
                    level="WARNING",
                    exception=e,
                )
            except Exception:
                current_app.logger.debug(
                    "Failed to log telemetry start failure via LoggingCore",
                    exc_info=True,
                )
    else:
        current_app.logger.info("SystemInit: Telemetry disabled via environment variable.")


def _ensure_tenant_gl_trees():
    """Provision every active tenant's chart in one atomic boot step.

    GLService.ensure_core_accounts() (and the GLTreeBuilder underneath it) is
    flush-only. Without a boundary here the boot step seeded rows into the
    session that were never committed, so a freshly created tenant arrived with
    no chart. One transaction around the loop makes the whole step idempotent
    and all-or-nothing: a failed tenant rolls back the entire seeding pass,
    and the caller's try/except in _ensure_system_integrity_inner() still logs
    and carries on with the remaining boot steps.
    """
    from models.tenant import Tenant
    from services.gl_service import GLService

    tenants = Tenant.query.filter_by(is_active=True).order_by(Tenant.id.asc()).all()
    with atomic_transaction("ensure_tenant_gl_trees"):
        for tenant in tenants:
            GLService.ensure_core_accounts(tenant_id=tenant.id, cleanup_extra=False)


def _ensure_tenant_pos_order_types():
    from models.pos_order_type import ensure_default_pos_order_types
    from models.tenant import Tenant
    from utils.db_safety import atomic_transaction
    from utils.tenanting import without_tenant_scope

    with without_tenant_scope():
        tenants = Tenant.query.filter_by(is_active=True).order_by(Tenant.id.asc()).all()
        for tenant in tenants:
            with atomic_transaction("ensure_pos_order_types"):
                ensure_default_pos_order_types(tenant.id)


def _full_reseed_allowed() -> bool:
    """A boot never overwrites permission sets an owner has customised.

    Re-applying the catalogue to every role on each start silently reversed
    edits made in the owner role form. The explicit flag restores the old,
    destructive behaviour for a deliberate repair only.
    """
    flag = (os.environ.get("AZAD_FULL_ROLE_RESEED") or "").strip().lower()
    if flag in ("1", "true", "yes", "y"):
        return True
    try:
        from config import Config

        return getattr(Config, "AZAD_FULL_ROLE_RESEED", False) is True
    except Exception:
        return False


def _log_permission_change(action: str, role, before: set[str], after: set[str]):
    """Record the old -> new code sets so a reseed is never silent."""
    try:
        from services.logging_core import LoggingCore

        LoggingCore.log_audit(
            action,
            "roles",
            getattr(role, "id", None),
            {
                "role_slug": getattr(role, "slug", None),
                "before": sorted(before),
                "after": sorted(after),
            },
        )
    except Exception as exc:  # pragma: no cover - audit is best-effort at boot
        current_app.logger.debug("SystemInit: role permission audit failed: %s", exc, exc_info=True)


# Newly introduced permissions must reach installations whose role sets are
# already populated. The normal seeder deliberately leaves those sets alone, so
# this list is additive-only: it never removes or reorders an existing code.
_ADDITIVE_ROLE_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "manager": ("view_maintenance",),
    "branch_manager": ("view_maintenance",),
    "accountant": ("view_maintenance",),
    "viewer": ("view_maintenance",),
    "maintenance_reception": ("view_maintenance",),
    "maintenance_engineer": ("view_maintenance",),
    "maintenance_cashier": ("view_maintenance",),
    "maintenance_closer": ("view_maintenance",),
    "maintenance_discount": ("view_maintenance",),
    "maintenance_settings": ("view_maintenance", "maintenance_discount"),
}


def _backfill_role_permissions(role, codes, get_perms) -> bool:
    """Add only missing codes to an existing, non-empty permission set."""
    if not role:
        return False
    existing = list(getattr(role, "permissions", None) or [])
    current_codes = {str(getattr(p, "code", "")) for p in existing}
    missing = [p for p in get_perms(*codes) if str(getattr(p, "code", "")) not in current_codes]
    if not missing:
        return False
    role.permissions = existing + missing
    _log_permission_change(
        "role_permissions_backfill",
        role,
        current_codes,
        current_codes | {str(getattr(p, "code", "")) for p in missing},
    )
    return True


def _assign_role_permissions(role, codes, get_perms, *, action: str = "role_permissions_seeded") -> bool:
    """Fill an empty permission set, but never overwrite a non-empty one.

    Returns True when a write happened. A full reseed needs the explicit
    ``AZAD_FULL_ROLE_RESEED`` flag, and either way the transition is audited.
    """
    if not role:
        return False
    desired = get_perms(*codes)
    desired_codes = {str(getattr(p, "code", "")) for p in desired}
    current = getattr(role, "permissions", None) or []
    current_codes = {str(getattr(p, "code", "")) for p in current}
    if current_codes and not _full_reseed_allowed():
        return False
    if current_codes == desired_codes:
        return False
    role.permissions = desired
    _log_permission_change(action, role, current_codes, desired_codes)
    return True


def _ensure_functional_roles():
    """Ensure functional roles exist: Manager, Seller, Branch Manager, Accountant with correct permissions."""
    with atomic_transaction("ensure_functional_roles"):
        roles = [
            {
                "name": "Manager",
                "name_ar": "مدير الشركة",
                "slug": "manager",
                "description": "Company manager - full operations except owner panel and user management",
            },
            {
                "name": "Seller",
                "name_ar": "بائع",
                "slug": "seller",
                "description": "Sales and customer-facing operations",
            },
            {
                "name": "Branch Manager",
                "name_ar": "مدير الفرع",
                "slug": "branch_manager",
                "description": "Manages a specific branch operations and staff",
            },
            {
                "name": "General Accountant",
                "name_ar": "محاسب",
                "slug": "accountant",
                "description": "Financial records, GL, and reports",
            },
            {
                "name": "Kitchen Staff",
                "name_ar": "طاقم المطبخ",
                "slug": "kitchen",
                "description": "Kitchen display (KDS) viewer - sees live kitchen orders only",
            },
            {
                "name": "Cashier",
                "name_ar": "أمين الصندوق",
                "slug": "cashier",
                "description": "POS cashier - processes sales and receipts, opens/closes register; no reports, costs, or ledger access",
            },
            {
                "name": "Inventory",
                "name_ar": "أمين المخزون",
                "slug": "inventory",
                "description": "Warehouse keeper - manages stock, products and inventory valuations; may inspect stock movement reports",
            },
            {
                "name": "Viewer",
                "name_ar": "مشاهد",
                "slug": "viewer",
                "description": "Read-only viewer - inspects reports, ledger and products without changing anything",
            },
            {
                "name": "Maintenance Reception",
                "name_ar": "استقبال الصيانة",
                "slug": "maintenance_reception",
                "description": "Maintenance reception - creates orders, checks warranty, registers devices",
            },
            {
                "name": "Maintenance Engineer",
                "name_ar": "مهندس الصيانة",
                "slug": "maintenance_engineer",
                "description": "Maintenance engineer - performs work, adds parts and services, changes status",
            },
            {
                "name": "Maintenance Cashier",
                "name_ar": "صندوق الصيانة",
                "slug": "maintenance_cashier",
                "description": "Maintenance cashier - collects deposits, closes orders, handles refunds",
            },
            {
                "name": "Maintenance Closer",
                "name_ar": "إغلاق الصيانة",
                "slug": "maintenance_closer",
                "description": "Maintenance closer - finalizes orders with discounts and returns",
            },
            {
                "name": "Maintenance Discount",
                "name_ar": "خصم الصيانة",
                "slug": "maintenance_discount",
                "description": "Maintenance discount approver - applies discounts within caps",
            },
            {
                "name": "Maintenance Settings",
                "name_ar": "إعدادات الصيانة",
                "slug": "maintenance_settings",
                "description": "Maintenance settings - manages settings, purchases, and overrides",
            },
        ]
        for r_data in roles:
            role = Role.query.filter((Role.slug == r_data["slug"]) | (Role.name == r_data["name"])).first()
            if not role:
                role = Role(
                    name=r_data["name"],
                    name_ar=r_data.get("name_ar"),
                    slug=r_data["slug"],
                    description=r_data["description"],
                )
                db.session.add(role)
                current_app.logger.info(f"SystemInit: Created role '{r_data['name']}'")

        perms = {p.code: p for p in Permission.query.all()}

        def get_perms(*codes):
            return [perms[c] for c in codes if c in perms]

        manager_role = Role.query.filter_by(slug="manager").first()
        if manager_role:
            manager_codes = [
                "manage_sales",
                "manage_purchases",
                "manage_products",
                "manage_customers",
                "manage_suppliers",
                "manage_payments",
                "manage_expenses",
                "view_reports",
                "manage_warehouse",
                "manage_store",
                "view_ledger",
                "manage_ledger",
                "manage_payroll",
                "view_kds",
                "override_sale_price",
                "pos_void_line",
                "pos_discount_override",
                "pos_no_sale_drawer",
                "pos_pay_in_out",
                "pos_authorize_override",
                "pos_view_expected",
                "pos_return",
                "view_maintenance",
                "manage_maintenance",
                "maintenance_receive",
                "maintenance_work",
                "maintenance_close",
                "maintenance_discount",
                "maintenance_override_discount",
                # Tenant-level configuration and internal approvals. These are
                # NOT platform-level: no backups, no global restore, no owner
                # logs, no cross-tenant access.
                "manage_settings",
                "manage_approvals",
                # Fixed assets are tenant accounting records: the company
                # manager owns their capitalization and depreciation, not just
                # the platform owner.
                "assets:view",
                "assets:manage",
                "assets:depreciate",
                # Tenant business modules: the manager must be able to open
                # every surface the sidebar shows, or the UI promises a page
                # the route then refuses with 403.
                "crm.view",
                "crm.manage",
                "view_customers",
                "support.view",
                "support.manage",
                "project.view",
                "project.manage",
                "hr.view",
                "hr.manage",
                "hr:leave_manage",
                "marketing.manage",
                "budget:create",
                "budget:approve",
                "grn:manage",
                "purchase_req:create",
                "purchase_req:approve",
            ]
            _assign_role_permissions(manager_role, manager_codes, get_perms)

        seller_role = Role.query.filter_by(slug="seller").first()
        if seller_role:
            seller_codes = [
                "manage_sales",
                "manage_customers",
                "view_customers",
                "view_reports",
                "view_kds",
            ]
            _assign_role_permissions(seller_role, seller_codes, get_perms)

        branch_mgr_role = Role.query.filter_by(slug="branch_manager").first()
        if branch_mgr_role:
            # Branch Manager: single-branch operations. May view branch ledger
            # and inventory but NOT company-wide accounting (manage_ledger) or
            # payroll (manage_payroll) — those stay with Manager/Accountant.
            branch_mgr_codes = [
                "manage_sales",
                "manage_purchases",
                "manage_products",
                "manage_customers",
                "manage_suppliers",
                "manage_payments",
                "manage_expenses",
                "view_reports",
                "manage_warehouse",
                "manage_store",
                "view_ledger",
                "view_kds",
                "override_sale_price",
                "pos_void_line",
                "pos_discount_override",
                "pos_no_sale_drawer",
                "pos_pay_in_out",
                "pos_authorize_override",
                "pos_return",
                "view_maintenance",
                "manage_maintenance",
                "maintenance_receive",
                "maintenance_work",
                "maintenance_close",
                "maintenance_discount",
                "maintenance_override_discount",
            ]
            _assign_role_permissions(branch_mgr_role, branch_mgr_codes, get_perms)

        acc_role = Role.query.filter_by(slug="accountant").first()
        if acc_role:
            acc_codes = [
                "manage_payments",
                "manage_expenses",
                "view_reports",
                "view_ledger",
                "manage_ledger",
                "manage_payroll",
                "pos_view_expected",
                "view_maintenance",
            ]
            _assign_role_permissions(acc_role, acc_codes, get_perms)

        kitchen_role = Role.query.filter_by(slug="kitchen").first()
        if kitchen_role:
            kitchen_codes = ["view_kds"]
            _assign_role_permissions(kitchen_role, kitchen_codes, get_perms)

        cashier_role = Role.query.filter_by(slug="cashier").first()
        if cashier_role:
            # POS cashier: executes sales/receipts and register ops only.
            # Explicitly NO view_reports (that stays with seller/manager),
            # NO view_ledger/manage_ledger, NO payroll/users, NO product
            # master data edits.
            cashier_codes = [
                "manage_sales",
                "manage_customers",
                "view_customers",
                "view_kds",
                "pos_void_line",
                "pos_discount_override",
                "pos_no_sale_drawer",
                "pos_pay_in_out",
                "pos_view_expected",
                "pos_return",
                "maintenance_close",
            ]
            _assign_role_permissions(cashier_role, cashier_codes, get_perms)

        inventory_role = Role.query.filter_by(slug="inventory").first()
        if inventory_role:
            # Warehouse keeper: stock, products and inventory valuations.
            # view_reports is granted so stock-movement reports and inventory
            # valuations are readable; no ledger, payroll or cash handling.
            inventory_codes = [
                "manage_products",
                "manage_warehouse",
                "view_reports",
                "view_products",
            ]
            _assign_role_permissions(inventory_role, inventory_codes, get_perms)

        viewer_role = Role.query.filter_by(slug="viewer").first()
        if viewer_role:
            # Read-only viewer: inspects reports, ledger and products without
            # changing anything. view_products gives ledger and report views
            # proper product contextualisation.
            viewer_codes = [
                "view_reports",
                "view_ledger",
                "view_products",
                "view_maintenance",
            ]
            _assign_role_permissions(viewer_role, viewer_codes, get_perms)

        maintenance_reception_role = Role.query.filter_by(slug="maintenance_reception").first()
        if maintenance_reception_role:
            _assign_role_permissions(maintenance_reception_role, ["view_maintenance", "maintenance_receive"], get_perms)

        maintenance_engineer_role = Role.query.filter_by(slug="maintenance_engineer").first()
        if maintenance_engineer_role:
            _assign_role_permissions(maintenance_engineer_role, ["view_maintenance", "maintenance_work"], get_perms)

        maintenance_cashier_role = Role.query.filter_by(slug="maintenance_cashier").first()
        if maintenance_cashier_role:
            _assign_role_permissions(maintenance_cashier_role, ["view_maintenance", "maintenance_close"], get_perms)

        maintenance_closer_role = Role.query.filter_by(slug="maintenance_closer").first()
        if maintenance_closer_role:
            _assign_role_permissions(
                maintenance_closer_role,
                ["view_maintenance", "maintenance_close", "maintenance_discount"],
                get_perms,
            )

        maintenance_discount_role = Role.query.filter_by(slug="maintenance_discount").first()
        if maintenance_discount_role:
            _assign_role_permissions(maintenance_discount_role, ["view_maintenance", "maintenance_discount"], get_perms)

        maintenance_settings_role = Role.query.filter_by(slug="maintenance_settings").first()
        if maintenance_settings_role:
            _assign_role_permissions(
                maintenance_settings_role,
                [
                    "view_maintenance",
                    "manage_maintenance",
                    "maintenance_override_discount",
                    "maintenance_discount",
                ],
                get_perms,
            )

        # Existing installs keep their customised sets; only the new codes are
        # added, and every transition is audited. This is what makes the
        # view_maintenance fallback and the settings role's base discount work
        # on a database that was seeded before this permission existed.
        for slug, codes in _ADDITIVE_ROLE_PERMISSIONS.items():
            _backfill_role_permissions(Role.query.filter_by(slug=slug).first(), codes, get_perms)


def _ensure_platform_reference_data():
    """Platform-wide reference data only — no tenant, branch, or warehouse.

    Base currency is ILS (matches utils.regional_defaults.FALLBACK_CURRENCY
    and Tenant.base_currency). Exchange rates are deliberately NOT seeded:
    transaction rates resolve from user input → manager's
    exchange_rate_records → online API → last record → input modal, so the
    general manager / tenant owns them (manually or online). The legacy
    ExchangeRate rows were dead data (written here, read by nothing).
    """
    with atomic_transaction("ensure_platform_reference_data"):
        from models import Currency, SystemSettings

        settings = SystemSettings.get_current()
        if settings.system_name in ("Azad Garage System", "Garage Management System"):
            settings.system_name = "Azad ERP System"
            settings.currency_symbol = "₪"
            settings.default_currency = "ILS"

        currencies = [
            {
                "code": "ILS",
                "name": "Israeli Shekel",
                "name_ar": "شيقل إسرائيلي",
                "symbol": "₪",
                "is_base": True,
            },
            {
                "code": "AED",
                "name": "UAE Dirham",
                "name_ar": "درهم إماراتي",
                "symbol": "د.إ",
                "is_base": False,
            },
            {
                "code": "USD",
                "name": "US Dollar",
                "name_ar": "دولار أمريكي",
                "symbol": "$",
                "is_base": False,
            },
        ]
        for c_data in currencies:
            curr = Currency.query.filter_by(code=c_data["code"]).first()
            if not curr:
                curr = Currency(
                    code=c_data["code"],
                    name=c_data["name"],
                    name_ar=c_data["name_ar"],
                    symbol=c_data["symbol"],
                    is_base=c_data["is_base"],
                    is_active=True,
                )
                db.session.add(curr)
                db.session.flush()
        # One-time legacy repair: installs seeded when AED was base move the
        # base flag to ILS. A manager-chosen non-AED base is left untouched.
        ils = Currency.query.filter_by(code="ILS").first()
        aed = Currency.query.filter_by(code="AED").first()
        if ils and not ils.is_base and aed and aed.is_base:
            aed.is_base = False
            ils.is_base = True


def _ensure_core_data():
    """Platform reference data only. Tenants/branches are created via Owner panel."""
    current_app.logger.info("SystemInit: Ensuring platform reference data...")
    _ensure_platform_reference_data()
    current_app.logger.info("SystemInit: Core Data Verification Complete.")

    try:
        from services.store_payment_method_service import StorePaymentMethodService

        with atomic_transaction("ensure_payment_defaults"):
            StorePaymentMethodService.ensure_defaults()
    except Exception as e:
        current_app.logger.warning(f"SystemInit: store payment methods seed skipped: {e}")

    try:
        from utils.seed_industry_fields import seed_industry_fields

        seed_industry_fields()
        current_app.logger.info("SystemInit: Industry fields seeded.")
    except Exception as e:
        current_app.logger.warning(f"SystemInit: industry fields seed skipped: {e}")


def _ensure_permissions():
    """Create all necessary permissions from single source (utils.constants)."""
    with atomic_transaction("ensure_permissions"):
        from utils.constants import PERMISSION_CATEGORIES, PERMISSION_CODES, PERMISSIONS

        permissions_data = [
            {
                "code": code,
                "name": PERMISSIONS.get(code, {}).get("en", code),
                "name_ar": PERMISSIONS.get(code, {}).get("ar", code),
                "category": PERMISSION_CATEGORIES.get(code, "admin"),
            }
            for code in PERMISSION_CODES
        ]
        added = []
        for p_def in permissions_data:
            if not Permission.query.filter_by(code=p_def["code"]).first():
                db.session.add(Permission(**p_def))
                added.append(p_def["code"])

        if added:
            current_app.logger.info("SystemInit: Created %s missing permissions.", len(added))
            _log_permission_change("permissions_seeded", None, set(), set(added))


def _ensure_owner_role():
    """Ensure Owner Role exists and has all permissions"""
    with atomic_transaction("ensure_owner_role"):
        role = Role.query.filter_by(slug="owner").first()
        created = role is None
        if created:
            role = Role(
                name="Owner",
                name_ar="المالك",
                slug="owner",
                description="Full system access (Master Key)",
                is_active=True,
            )
            db.session.add(role)
            current_app.logger.info("SystemInit: Created Owner Role.")

        # Seed a full set only for a fresh/empty role. An owner-customised set
        # is never rewritten on boot without the explicit reseed flag.
        all_perms = Permission.query.all()
        _assign_role_permissions(
            role,
            [p.code for p in all_perms],
            lambda *codes: [p for p in all_perms if p.code in codes],
            action="role_permissions_seeded" if created else "role_permissions_reseeded",
        )
        return role


def _ensure_super_admin_role():
    """Ensure Super Admin Role exists"""
    with atomic_transaction("ensure_super_admin_role"):
        role = Role.query.filter_by(slug="super_admin").first()
        if not role:
            role = Role(
                name="Super Admin",
                name_ar="مدير عام",
                slug="super_admin",
                description="Full system access (except Owner Panel)",
                is_active=True,
            )
            db.session.add(role)
            current_app.logger.info("SystemInit: Created Super Admin Role.")

        all_perms = Permission.query.all()
        _assign_role_permissions(
            role,
            [p.code for p in all_perms],
            lambda *codes: [p for p in all_perms if p.code in codes],
        )


def _ensure_developer_role():
    """Ensure Developer Role exists and has all permissions (for trusted developers)"""
    with atomic_transaction("ensure_developer_role"):
        role = Role.query.filter_by(slug="developer").first()
        if not role:
            role = Role(
                name="Developer",
                name_ar="مطوّر",
                slug="developer",
                description="System developer with full access (excluding sensitive owner-only UIs unless allowed)",
                is_active=True,
            )
            db.session.add(role)
            current_app.logger.info("SystemInit: Created Developer Role.")

        # Developer should have all permissions to facilitate maintenance.
        # As with owner/super_admin, only a fresh or empty set is seeded.
        all_perms = Permission.query.all()
        _assign_role_permissions(
            role,
            [p.code for p in all_perms],
            lambda *codes: [p for p in all_perms if p.code in codes],
        )


def _owner_promotion_allowed() -> bool:
    """Explicit opt-in required before bootstrapping promotes a user to owner."""
    flag = (os.environ.get("ALLOW_PROMOTE_EXISTING_OWNER") or "").strip().lower()
    if flag in ("1", "true", "yes", "y"):
        return True
    try:
        from config import Config

        return getattr(Config, "ALLOW_PROMOTE_EXISTING_OWNER", False) is True
    except Exception:
        return False


def _ensure_owner_user(role):
    """Ensure the Master Owner User exists"""
    with atomic_transaction("ensure_owner_user"):
        username = current_app.config.get("OWNER_USERNAME", "owner")
        email = current_app.config.get("OWNER_EMAIL", "owner@system.local")

        user = User.query.filter_by(is_owner=True).first()
        created = False

        if user is not None and getattr(user, "tenant_id", None) is not None and not _owner_promotion_allowed():
            raise RuntimeError(
                "Refusing to use a tenant-scoped owner as the platform owner. "
                "Choose another OWNER_USERNAME or set ALLOW_PROMOTE_EXISTING_OWNER=1 explicitly."
            )

        if not user:
            candidate = User.query.filter_by(username=username).first()
            if candidate:
                if not _owner_promotion_allowed():
                    raise RuntimeError(
                        f"Refusing to promote existing user '{username}' to platform owner during boot. "
                        "Create a distinct OWNER_USERNAME or set ALLOW_PROMOTE_EXISTING_OWNER=1 explicitly."
                    )
                user = candidate
                user.is_owner = True
                user.role = role
                current_app.logger.warning(
                    "SystemInit: Explicit opt-in — promoted existing user '%s' to Owner.", username
                )
                return user, created

        if not user:
            password = current_app.config.get("OWNER_PASSWORD")
            if not password:
                raise RuntimeError(
                    "OWNER_PASSWORD must be set in environment or config. "
                    "Refusing to create owner with weak default password."
                )
            user = User(
                username=username,
                email=email,
                full_name="System Owner",
                full_name_ar="مالك النظام",
                role=role,
                is_owner=True,
                is_active=True,
                email_verified=True,
            )
            user.set_password(password)
            db.session.add(user)
            created = True
            current_app.logger.warning(f"SystemInit: [MASTER KEY PLANTED] User: {username} created.")
        else:
            if user.role != role:
                user.role = role
            if email and "@" in email and not email.endswith("@system.local"):
                if not user.email or user.email.endswith("@system.local") or user.email != email:
                    conflict_user = User.query.filter(and_(User.email == email, User.id != user.id)).first()
                    if conflict_user:
                        current_app.logger.warning(
                            "SystemInit: Skipped owner email update to '%s' because it is already used by user '%s' (id=%s).",
                            email,
                            getattr(conflict_user, "username", "unknown"),
                            getattr(conflict_user, "id", None),
                        )
                    else:
                        user.email = email
        return user, created


def _record_server_activation(owner_user, owner_created: bool):
    try:
        import json
        import platform
        import socket
        from datetime import datetime

        from models import SecurityAlert, SystemSettings
        from utils.telemetry import get_machine_signature

        settings = SystemSettings.get_current()
        signature = get_machine_signature()
        stored_signature = settings.get_custom_setting("activation_machine_signature")

        event = None
        severity = None
        title = None
        if stored_signature is None:
            event = "first_activation"
            severity = "high"
            title = "تم تفعيل النظام على هذا السيرفر لأول مرة"
        elif stored_signature != signature:
            event = "server_changed"
            severity = "critical"
            title = "تم تشغيل النظام على سيرفر مختلف"

        if event is None:
            return

        host = socket.gethostname()
        os_name = platform.system()
        os_release = platform.release()
        machine = platform.machine()
        processor = platform.processor()

        details = {
            "event": event,
            "hostname": host,
            "os": os_name,
            "os_release": os_release,
            "machine": machine,
            "processor": processor,
            "signature": signature,
            "previous_signature": stored_signature,
            "owner_created": bool(owner_created),
            "timestamp": datetime.now(UTC).isoformat(),
        }

        description = json.dumps(details, ensure_ascii=False, indent=2)

        alert = SecurityAlert(
            alert_type="system_activation",
            severity=severity,
            title=title,
            description=description,
            user_id=getattr(owner_user, "id", None),
            username=getattr(owner_user, "username", None),
        )
        with atomic_transaction("record_server_activation"):
            db.session.add(alert)

            settings.set_custom_setting("activation_machine_signature", signature)
            settings.set_custom_setting("activation_machine_signature_at", details["timestamp"])

        owner_email = getattr(owner_user, "email", None) or current_app.config.get("OWNER_EMAIL")
        if owner_email and "@" in owner_email and not owner_email.endswith("@system.local"):
            # Telemetry removed to prevent hangs
            pass

        if not current_app.config.get("MAIL_USERNAME") or not current_app.config.get("MAIL_PASSWORD"):
            return

        if os.environ.get("DISABLE_TELEMETRY"):
            current_app.logger.info("SystemInit: Mail sending skipped (DISABLE_TELEMETRY).")
            return

        from flask_mail import Message

        from extensions import mail

        msg = Message(
            subject=title or "",
            recipients=[owner_email or ""],
            body=(
                f"{title}\n\n"
                f"Hostname: {host}\n"
                f"OS: {os_name} {os_release}\n"
                f"Machine: {machine}\n"
                f"Signature: {signature}\n"
                f"Previous: {stored_signature or '-'}\n"
                f"Time: {details['timestamp']}\n"
            ),
        )
        mail.send(msg)
    except Exception as e:
        import sys
        import traceback

        sys.stderr.write(f"[SYSTEM_INIT_ERROR] _record_server_activation failed: {e}\n")
        traceback.print_exc()
        try:
            from services.logging_core import LoggingCore

            LoggingCore.log_error(
                message=str(e),
                category="SYSTEM_INIT",
                source="utils.system_init._record_server_activation",
                level="ERROR",
                exception=e,
            )
        except Exception:
            current_app.logger.debug("Failed to log server activation failure via LoggingCore", exc_info=True)
