"""Canonical security enums for RBAC — single source of truth for roles and permissions.

Role slugs map 1:1 to existing DB values (models/roles.slug column).
Permission codes map 1:1 to existing DB values (permissions.code column).
All string comparisons throughout the codebase MUST reference these enum members
instead of bare string literals.
"""

from enum import StrEnum


class RoleEnum(StrEnum):
    OWNER = "owner"
    DEVELOPER = "developer"
    SUPER_ADMIN = "super_admin"
    MANAGER = "manager"
    BRANCH_MANAGER = "branch_manager"
    ACCOUNTANT = "accountant"
    SELLER = "seller"
    CASHIER = "cashier"
    # The remaining seeded slugs. They are ordinary tenant roles (no platform
    # authority), but they must live here so level checks and the owner role
    # form cannot drift from the 17 roles the seeder actually installs.
    KITCHEN = "kitchen"
    INVENTORY = "inventory"
    VIEWER = "viewer"
    MAINTENANCE_RECEPTION = "maintenance_reception"
    MAINTENANCE_ENGINEER = "maintenance_engineer"
    MAINTENANCE_CASHIER = "maintenance_cashier"
    MAINTENANCE_CLOSER = "maintenance_closer"
    MAINTENANCE_DISCOUNT = "maintenance_discount"
    MAINTENANCE_SETTINGS = "maintenance_settings"

    @classmethod
    def all_slugs(cls):
        """Every seeded role slug (platform + tenant)."""
        return frozenset(member.value for member in cls)

    @classmethod
    def tenant_slugs(cls):
        """Slugs that never carry platform authority."""
        return cls.all_slugs() - cls.global_scope()

    @classmethod
    def global_scope(cls):
        """Roles that operate across all tenants (platform-level)."""
        return frozenset({cls.OWNER, cls.DEVELOPER, cls.SUPER_ADMIN})

    @classmethod
    def company_admin(cls):
        """Roles that can administer a single tenant."""
        return frozenset({cls.SUPER_ADMIN, cls.MANAGER})

    @classmethod
    def company_admin_values(cls):
        """String values of company-admin roles for DB-slug comparisons."""
        return tuple(r.value for r in cls.company_admin())

    @classmethod
    def financial(cls):
        """Roles with access to financial / accounting surfaces."""
        return frozenset(
            {
                cls.OWNER,
                cls.DEVELOPER,
                cls.SUPER_ADMIN,
                cls.ACCOUNTANT,
                cls.BRANCH_MANAGER,
            }
        )

    @classmethod
    def financial_values(cls):
        """String values of financial roles for DB-slug comparisons."""
        return tuple(r.value for r in cls.financial())

    @classmethod
    def global_scope_values(cls):
        """String values of global-scope roles for DB-slug comparisons."""
        return tuple(r.value for r in cls.global_scope())

    @classmethod
    def restricted_pricing(cls):
        """Roles that CANNOT override prices or apply discounts."""
        return frozenset({cls.SELLER, cls.CASHIER})

    @classmethod
    def restricted_pricing_values(cls):
        """String values of restricted-pricing roles for DB-slug comparisons."""
        return tuple(r.value for r in cls.restricted_pricing())


# Five codes that no route or service ever checks. They stay in the catalogue
# so historical audit rows still resolve, but the owner role form hides them
# and the seeder no longer rewrites them onto roles.
RETIRED_PERMISSION_CODES = frozenset(
    {
        "manage_settings",
        "manage_approvals",
        "printing.print",
        "printing.settings",
        "view_purchases",
    }
)


class PermissionEnum(StrEnum):
    MANAGE_SALES = "manage_sales"
    MANAGE_PURCHASES = "manage_purchases"
    MANAGE_PRODUCTS = "manage_products"
    MANAGE_CUSTOMERS = "manage_customers"
    MANAGE_SUPPLIERS = "manage_suppliers"
    MANAGE_PAYMENTS = "manage_payments"
    MANAGE_EXPENSES = "manage_expenses"
    VIEW_REPORTS = "view_reports"
    MANAGE_WAREHOUSE = "manage_warehouse"
    MANAGE_STORE = "manage_store"
    VIEW_LEDGER = "view_ledger"
    MANAGE_LEDGER = "manage_ledger"
    ADMIN = "admin"
    MANAGE_USERS = "manage_users"
    MANAGE_BACKUPS = "manage_backups"
    MANAGE_PAYROLL = "manage_payroll"
    CRM_VIEW = "crm.view"
    CRM_MANAGE = "crm.manage"
    SUPPORT_VIEW = "support.view"
    SUPPORT_MANAGE = "support.manage"
    PROJECT_VIEW = "project.view"
    PROJECT_MANAGE = "project.manage"
    HR_VIEW = "hr.view"
    HR_MANAGE = "hr.manage"
    MARKETING_MANAGE = "marketing.manage"
    PRINTING_PRINT = "printing.print"
    PRINTING_SETTINGS = "printing.settings"
    VIEW_KDS = "view_kds"
    OVERRIDE_SALE_PRICE = "override_sale_price"
    # Phase 3 — POS security & manager overrides
    POS_VOID_LINE = "pos_void_line"
    POS_DISCOUNT_OVERRIDE = "pos_discount_override"
    POS_NO_SALE_DRAWER = "pos_no_sale_drawer"
    POS_PAY_IN_OUT = "pos_pay_in_out"
    POS_AUTHORIZE_OVERRIDE = "pos_authorize_override"
    POS_VIEW_EXPECTED = "pos_view_expected"
    # Phase 4 — smart returns (RMA) at the register
    POS_RETURN = "pos_return"
    # Parity with utils.constants.PERMISSION_CODES. A code that is absent from
    # this enum can be checked by a route but can never be reasoned about by
    # the role form, the seeder audit, or an assurance test.
    VIEW_COSTS = "view_costs"
    BUDGET_CREATE = "budget:create"
    BUDGET_APPROVE = "budget:approve"
    MANAGE_SETTINGS = "manage_settings"
    MANAGE_APPROVALS = "manage_approvals"
    VIEW_PRODUCTS = "view_products"
    VIEW_CUSTOMERS = "view_customers"
    VIEW_PURCHASES = "view_purchases"
    ASSETS_VIEW = "assets:view"
    ASSETS_MANAGE = "assets:manage"
    ASSETS_DEPRECIATE = "assets:depreciate"
    GRN_MANAGE = "grn:manage"
    PURCHASE_REQ_CREATE = "purchase_req:create"
    PURCHASE_REQ_APPROVE = "purchase_req:approve"
    HR_LEAVE_MANAGE = "hr:leave_manage"
    VIEW_MAINTENANCE = "view_maintenance"
    MANAGE_MAINTENANCE = "manage_maintenance"
    MAINTENANCE_RECEIVE = "maintenance_receive"
    MAINTENANCE_WORK = "maintenance_work"
    MAINTENANCE_CLOSE = "maintenance_close"
    MAINTENANCE_DISCOUNT = "maintenance_discount"
    MAINTENANCE_OVERRIDE_DISCOUNT = "maintenance_override_discount"

    @classmethod
    def all_codes(cls):
        """Every canonical permission code, including retired ones."""
        return frozenset(member.value for member in cls)

    @classmethod
    def retired_codes(cls):
        """Codes kept for historical audit rows but granted to no new role."""
        return frozenset(RETIRED_PERMISSION_CODES)

    @classmethod
    def active_codes(cls):
        return cls.all_codes() - cls.retired_codes()

    @classmethod
    def is_retired(cls, code: str) -> bool:
        return code in RETIRED_PERMISSION_CODES

    @classmethod
    def from_code(cls, code: str):
        """Resolve a raw permission-code string to a PermissionEnum member, or None."""
        if not code:
            return None
        try:
            return cls(code)
        except ValueError:
            return None
