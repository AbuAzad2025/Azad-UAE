"""Single manifest of every seedable data set in the system.

Why this exists
---------------
Seeding was spread across eight modules with no index: ``utils/system_init.py``,
``utils/seed_industry_fields.py``, ``models/gl_account_registry.py``,
``models/_constants.py``, ``models/pos_order_type.py``,
``services/store_payment_method_service.py``,
``services/saas_provisioning_service.py`` and
``services/document_sequence_service.py``. Nothing recorded which of those
actually run on a given boot. That is how AGENTS.md came to claim "37 perms /
8 roles / 76 industry fields" when the real counts are 36 / 9 / 74, and how
``scripts/ops/repair_accounting_data.py`` came to carry a docstring claiming it runs
at startup when it has no production caller.

This module is the index. It is **pure data plus dotted callables** - importing it
touches no database and inserts nothing. ``app/bootstrap.py`` reads it at boot to
*verify* what is present; it never seeds from here, because every entry already
has an owner that knows how to seed itself idempotently.

Scope vocabulary
----------------
``platform``
    One copy for the whole install. Seeded once, at boot.
``tenant``
    One copy per tenant. Seeded at tenant creation, then repaired on each boot
    for tenants that already exist.
``lazy``
    Created on first read rather than up front. Correct for anything that belongs
    to a single business object.
``deliberate``
    Intentionally not seeded. The operator or tenant creates it. Listed here so a
    later reader does not "fix" it - ``packages`` is the important one: the owner
    panel owns SaaS pricing, and auto-seeding it would silently override a
    product decision (``dev/scripts/first_run_dev.py:160``).

The counts in ``expected`` are asserted against the source, not estimated.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SeedSet:
    """One seedable data set.

    Attributes:
        key: Stable identifier, safe to use in logs and tests.
        label: Human description.
        scope: ``platform`` | ``tenant`` | ``lazy`` | ``deliberate``.
        seeder: Dotted path to the callable that seeds it, or ``None`` when the
            data set is not seeded at all.
        expected: The number the probe is compared against. ``None`` means "no
            expectation is declared for this set" and the probe result is then
            *reported but not judged* - see ``check``.
        source: Where the data set is defined, for a reader who wants the rows.
        note: Why it is wired the way it is.
        verify: Dotted path to a zero-argument callable returning a number.
            Optional; a set without one is reported as unchecked.
        check: How ``expected`` compares to the probe result.
            ``"at_least"`` (default) is satisfied when ``actual >= expected`` -
            the right shape for "this much should have been seeded".
            ``"at_most"`` is satisfied when ``actual <= expected``, used for
            integrity invariants on lazy data where asserting a row *count*
            would be wrong: a tenant that has never opened the invoices page
            legitimately has zero invoice settings, but must never have two.

    ``expected=None`` is deliberately not a free pass. An earlier version of
    ``app/bootstrap.py`` folded "no expectation" into the healthy bucket, so a
    probe could run, its number be discarded, and the set still be reported as
    healthy. The per-tenant GL chart of accounts - the most safety-critical set
    in the manifest - sat in exactly that bucket.
    """

    key: str
    label: str
    scope: str
    seeder: str | None
    expected: int | None
    source: str
    note: str = ""
    verify: str | None = None
    check: str = "at_least"
    tags: tuple[str, ...] = field(default_factory=tuple)

    def satisfied_by(self, actual: int) -> bool:
        """Is ``actual`` acceptable for this set? Requires ``expected``."""
        if self.expected is None:
            raise ValueError(f"seed set {self.key!r} declares no expected value")
        if self.check == "at_most":
            return actual <= self.expected
        if self.check == "at_least":
            return actual >= self.expected
        raise ValueError(f"seed set {self.key!r} has unknown check {self.check!r}")

    def verdict(self, actual: int, *, has_tenants: bool = True) -> tuple[str, str]:
        """Classify a probe result as (bucket, detail) for the boot report.

        Tenant-scoped sets are measured with a min-across-active-tenants probe,
        and those return 0 when the platform has no tenants yet. Comparing that
        0 against a floor of 100 reported every tenant set as VIOLATED on a
        freshly seeded install that has simply not had its first tenant created -
        a false alarm in the one situation an operator is most likely to be
        staring at the log.

        So "there is nothing to measure" is a distinct outcome from "measured and
        wrong": it goes to ``unmeasured``, which states the number and declines to
        judge it, the same honest bucket used when no expectation is declared.
        """
        if self.expected is None:
            return "unmeasured", f"{self.key}={actual} (no expected declared)"
        if not has_tenants and self.scope == "tenant":
            return "unmeasured", f"{self.key}={actual} (no active tenant yet)"
        if self.satisfied_by(actual):
            return "satisfied", f"{self.key}={actual}"
        return "violated", f"{self.key}={actual} (expected {self.check} {self.expected})"


# -- Platform-wide, seeded at every boot --------------------------------------

PLATFORM_SEEDS: tuple[SeedSet, ...] = (
    SeedSet(
        key="permissions",
        label="Role permissions",
        scope="platform",
        seeder="utils.system_init._ensure_permissions",
        expected=58,
        source="utils/constants.py:PERMISSION_CODES",
        note="Re-applied on every boot; the owner role is granted all of them.",
        verify="utils.seed_manifest_probe.count_permissions",
        tags=("rbac",),
    ),
    SeedSet(
        key="roles",
        label="System roles (owner, super_admin, developer + 14 functional)",
        scope="platform",
        seeder="utils.system_init._ensure_owner_role/_ensure_super_admin_role/"
        "_ensure_developer_role/_ensure_functional_roles",
        expected=17,
        source="utils/system_init.py",
        note="owner, super_admin, developer, manager, seller, branch_manager, accountant, "
        "kitchen, cashier, inventory, viewer, maintenance_reception, maintenance_engineer, "
        "maintenance_cashier, maintenance_closer, maintenance_discount, maintenance_settings",
        verify="utils.seed_manifest_probe.count_roles",
        tags=("rbac",),
    ),
    SeedSet(
        key="currencies",
        label="Base currencies",
        scope="platform",
        seeder="utils.system_init._ensure_platform_reference_data",
        expected=3,
        source="utils/system_init.py:318",
        note="ILS (base), AED, USD. Exchange rates are deliberately NOT seeded - the legacy rows were dead data.",
        verify="utils.seed_manifest_probe.count_currencies",
        tags=("finance", "i18n"),
    ),
    SeedSet(
        key="industry_field_definitions",
        label="Product field definitions per industry",
        scope="platform",
        seeder="utils.seed_industry_fields.seed_industry_fields",
        expected=74,
        source="utils/seed_industry_fields.py",
        note="13 core fields + 61 industry-specific across 12 industries.",
        verify="utils.seed_manifest_probe.count_industry_fields",
        tags=("catalog",),
    ),
    SeedSet(
        key="system_settings",
        label="System settings singleton",
        scope="platform",
        seeder="models.system_settings.SystemSettings.get_current",
        expected=1,
        source="models/system_settings.py",
        note="Created on first read; every other value is a column default.",
        verify="utils.seed_manifest_probe.count_system_settings",
        tags=("platform",),
    ),
    SeedSet(
        key="security_alerts",
        label="Server activation record",
        scope="platform",
        seeder="utils.system_init._record_server_activation",
        expected=1,
        source="utils/system_init.py",
        note="Written once, on the first boot that creates the owner.",
        verify="utils.seed_manifest_probe.count_activation_alerts",
        tags=("platform", "audit"),
    ),
)


# -- Per tenant, repaired on every boot for tenants that exist ----------------

TENANT_SEEDS: tuple[SeedSet, ...] = (
    SeedSet(
        key="gl_accounts",
        label="Chart of accounts",
        scope="tenant",
        seeder="services.gl_service.GLService.ensure_core_accounts",
        expected=118,
        source="models/gl_account_registry.py:BASE_ACCOUNTS",
        note="118 base accounts (102 + 5 payroll statutory/pension + excise + zakat + withholding, Nov 2026 "
        "+ 5 maintenance accounts: AR/revenue/parts-cost/deposit/cash-difference, Nov 2026) + the "
        "tenant's industry extension (49 across 13 industries) + 2 liquidity "
        "accounts per active branch. Self-healing: matches on code and repairs "
        "name/type/parent/header/level/contra.",
        verify="utils.seed_manifest_probe.min_gl_accounts_for_active_tenant",
        tags=("finance", "gl"),
    ),
    SeedSet(
        key="gl_account_mappings",
        label="GL concept to account mappings",
        scope="tenant",
        seeder="services.gl_service.GLService.ensure_gl_mappings",
        expected=0,
        check="at_most",
        source="services/gl_provisioning_service.py",
        note="Gated on ENABLE_DYNAMIC_GL_MAPPING. Accounts are created without "
        "mappings, so a tenant created outside the Owner panel gets accounts "
        "but no mappings.",
        verify="utils.seed_manifest_probe.count_tenants_missing_required_gl_mappings",
        tags=("finance", "gl"),
    ),
    SeedSet(
        key="pos_order_types",
        label="POS order types",
        scope="tenant",
        seeder="models.pos_order_type.ensure_default_pos_order_types",
        expected=6,
        verify="utils.seed_manifest_probe.min_pos_order_types_for_active_tenant",
        source="models/pos_order_type.py:DEFAULT_POS_ORDER_TYPES",
        note="Seeded at tenant creation in the Owner panel, not on every boot.",
        tags=("pos", "tenant-creation"),
    ),
    SeedSet(
        key="store_payment_methods",
        label="Storefront payment methods",
        scope="tenant",
        seeder="services.store_payment_method_service.StorePaymentMethodService.ensure_defaults",
        expected=5,
        source="services/store_payment_method_service.py",
        note="cod/bank_transfer/card/e_wallet/online_pay. Only cod is enabled by "
        "default. Seeded for tenant 1 at boot; other tenants get them lazily.",
        verify="utils.seed_manifest_probe.min_store_payment_methods_for_active_tenant",
        tags=("store",),
    ),
    SeedSet(
        key="branches",
        label="Branches",
        scope="tenant",
        seeder=None,
        expected=1,
        source="routes/branches.py",
        note="Operator-created, so there is no seeder to name - but 'no seeder' "
        "does not mean 'not worth checking'. A tenant with zero active branches "
        "cannot record a sale, so this is a liveness invariant, and the probe "
        "below asserts it. The manifest previously declared seeder=None, which "
        "made verify_seed_manifest skip the set on its `seeder is None` branch, "
        "leaving the one tenant set that must never be empty completely "
        "unchecked. Creating a branch also seeds its 1110-B/1120-B liquidity "
        "accounts via the Branch after_insert listener.",
        verify="utils.seed_manifest_probe.min_branches_for_active_tenant",
        tags=("deliberate-empty",),
    ),
)


# -- Created on first use -----------------------------------------------------

LAZY_SEEDS: tuple[SeedSet, ...] = (
    SeedSet(
        key="document_sequences",
        label="Numbering sequences",
        scope="lazy",
        seeder="services.document_sequence_service.DocumentSequenceService.get_or_create",
        expected=1,
        check="at_most",
        source="services/document_sequence_service.py",
        note="sale, purchase, payment, receipt, gl_entry, cheque, invoice, "
        "return, expense, budget, bank_reconciliation, "
        "bank_reconciliation_sequence, asset, quotation, shipment, transfer, "
        "purchase_requisition, purchase_order, goods_receipt. Locked with "
        "SELECT ... FOR UPDATE on first use.",
        verify="utils.seed_manifest_probe.max_document_sequences_per_document_type",
        tags=("numbering",),
    ),
    SeedSet(
        key="tenant_stores",
        label="Tenant storefronts",
        scope="lazy",
        seeder="services.store_service.StoreService.ensure_tenant_store",
        expected=1,
        check="at_most",
        source="services/store_service.py",
        note="Created on first store access.",
        verify="utils.seed_manifest_probe.max_tenant_stores_per_active_tenant",
        tags=("store",),
    ),
    SeedSet(
        key="invoice_settings",
        label="Legacy invoice settings rows",
        scope="lazy",
        seeder=None,
        expected=1,
        check="at_most",
        source="migrations/versions/6a4b7c8d9e30_print_overlay_to_tenant.py",
        note="RETIRED: the tenant profile owns every document fact and 6a4b7c8d9e30 backfills the print-only columns onto tenants. Nothing seeds an InvoiceSettings row anymore; the probe only guards against duplicate legacy rows before they are dropped.",
        verify="utils.seed_manifest_probe.max_invoice_settings_per_active_tenant",
        tags=("invoicing",),
    ),
    SeedSet(
        key="integration_settings",
        label="Integration settings",
        scope="lazy",
        seeder="models.integration_settings.IntegrationSettings.get_service_config",
        expected=1,
        check="at_most",
        source="models/integration_settings.py",
        note="Created on first read of a service config.",
        verify="utils.seed_manifest_probe.max_integration_settings_per_active_tenant",
        tags=("integrations",),
    ),
)


# -- Intentionally NOT seeded -------------------------------------------------
#
# These are listed so their absence is a recorded decision rather than an
# apparent oversight. None of them is a platform "basic": each belongs to a
# tenant's own business, and inventing rows would put data in the system that no
# operator asked for. The tenant-dropdown template already hardcodes eleven
# currency codes against three seeded rows, which is the shape of problem this
# comment exists to prevent.

DELIBERATELY_UNSEEDED: tuple[SeedSet, ...] = (
    SeedSet(
        key="packages",
        label="SaaS packages",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="services/saas_provisioning_service.py:seed_packages",
        note="DELIBERATE. The platform owner creates SaaS packages from the "
        "Owner panel (payment_vault/packages-management). An idempotent "
        "seeder exists but is deliberately not called at boot - see "
        "dev/scripts/first_run_dev.py:160 and scripts/ops/first_run_prod.py:18.",
        tags=("deliberate-empty", "saas"),
    ),
    SeedSet(
        key="expense_categories",
        label="Expense categories",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="routes/expenses.py",
        note="Tenant business data. Created by the operator.",
        tags=("deliberate-empty",),
    ),
    SeedSet(
        key="product_categories",
        label="Product categories",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="services/product_service.py",
        note="Tenant business data. Created by the operator.",
        tags=("deliberate-empty",),
    ),
    SeedSet(
        key="departments_job_positions_leave_types",
        label="HR structures (departments, job positions, leave types)",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="services/hr_service.py",
        note="Tenant business data. Departments, job positions and leave types "
        "reflect how this particular company is organised, so the operator sets them "
        "up; a generic guess would put wrong rows in front of their staff.",
        tags=("deliberate-empty", "hr"),
    ),
    SeedSet(
        key="crm_stages_and_teams",
        label="CRM stages and teams",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="models/crm.py",
        note="Tenant business data. CRM stages are a sales-process decision with "
        "consequences for reporting, so each company defines its own pipeline.",
        tags=("deliberate-empty", "crm"),
    ),
    SeedSet(
        key="helpdesk_categories",
        label="Ticket categories and priorities",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="models/helpdesk.py",
        note="Tenant business data. Ticket categories and priorities are a support "
        "policy choice; the defaults belong to the company, not to the platform.",
        tags=("deliberate-empty", "helpdesk"),
    ),
    SeedSet(
        key="cost_profit_fiscal_positions",
        label="Cost centres, profit centres, fiscal positions",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="models/cost_center.py, models/profit_center.py, models/fiscal_position.py",
        note="Tenant business data. These are allocation structures specific to this "
        "company's cost and profit analysis, and a platform default would "
        "misstate its management accounts.",
        tags=("deliberate-empty", "finance"),
    ),
    SeedSet(
        key="customs_taxes_and_rules",
        label="Customs taxes and tax calculation rules",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="models/advanced_accounting.py",
        note="Tenant business data. Customs duties and calculation rules depend on the "
        "tenant's trade and its contractual agreements.",
        tags=("deliberate-empty", "finance"),
    ),
    SeedSet(
        key="gl_periods",
        label="Accounting periods",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="routes/ledger.py",
        note="Created by the explicit close-month action, never in bulk: an "
        "auto-created period would silently lock a month.",
        tags=("deliberate-empty", "finance"),
    ),
    SeedSet(
        key="exchange_rates",
        label="Exchange rates",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="models/currency.py, models/exchange_rate_record.py",
        note="DELIBERATE. Rates are entered by the operator or fetched from the "
        "configured provider. utils/system_init.py:303 records that the legacy "
        "seeded rows were dead data - written but read by nothing.",
        tags=("deliberate-empty", "finance"),
    ),
    SeedSet(
        key="units_of_measure",
        label="Units of measure",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="models/product.py:unit (free text)",
        note="No table exists. utils/constants.py:PRODUCT_UNITS looks like a "
        "master list but has exactly one reference in the repo - its own "
        "definition. products.unit is free text defaulting to 'piece'.",
        tags=("deliberate-empty", "catalog"),
    ),
    SeedSet(
        key="vat_rates",
        label="VAT rates",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="utils/tax_settings.py, models/tenant.py",
        note="No table. Rates live in tenant/system-settings columns; "
        "VAT_RATES_BY_COUNTRY in utils/tax_settings.py is a display fallback "
        "only, and default_tax_rate() returns zero unless the tenant has set one.",
        tags=("deliberate-empty", "finance"),
    ),
    # -- Load-bearing but not a boot path. Recorded so nobody deletes them. --
    SeedSet(
        key="gl_accounting_setup_service",
        label="GL accounting setup service (REMOVED - superseded)",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="services/gl_accounting_setup.py (deleted)",
        note="DELETED as redundant, not lost. Its two jobs are both covered by "
        "GLService.ensure_core_accounts: GLTreeBuilder.build for the accounts and "
        "GLService.ensure_gl_mappings for the concept rows, both driven by "
        "GL_MODULE_DEFINITIONS in models/gl_account_registry.py (16 modules) and "
        "GL_CONCEPT_REGISTRY in models/_constants.py (63 concepts). Its own "
        "DEFAULT_CONCEPT_RULES held 40 ConceptSetupRule entries - a stale second "
        "copy that had drifted from the registry (VAT_OUTPUT pointed at 2130, "
        "which is Deferred Cheques Payable, and PAYROLL_EXPENSE at 6100, which is "
        "a header that cannot be posted to). That copy was deliberately NOT "
        "ported: carrying known-wrong rules into the new engine would be worse "
        "than dropping them. The two conftest fixtures and ils_coa that called it "
        "were repointed first, so the removal lost no coverage of the live path.",
        tags=("deliberate-empty", "gl", "removed-superseded"),
    ),
    SeedSet(
        key="accounting_repair",
        label="Opt-in accounting data repair (deliberately NOT on the boot path)",
        scope="deliberate",
        seeder=None,
        expected=None,
        source="scripts/ops/repair_accounting_data.py",
        note="Deliberately excluded from app/bootstrap.py. It carries four rules: "
        "(1) ensure a default merchant Customer exists; (2) link Products with a "
        "null merchant_customer_id to it; (3) backfill legacy cheque GL entries "
        "missing reference_type/reference_id; (4) post an opening-inventory "
        "adjustment when a real difference exists. Rules 1 and 2 were NOT ported "
        "into boot: they fabricate business data, creating a synthetic 'Default "
        "Merchant' and attaching every product that has no merchant to it. A "
        "product with no merchant partner is legitimately NULL - "
        "services/reports_query_service.py selects merchant-share rows with "
        "merchant_customer_id.isnot(None) and routes/products.py sets the field "
        "from an explicit form input - so auto-assigning a placeholder would make "
        "every product read as a revenue-share arrangement. Rules 3 and 4 were NOT "
        "ported either: rule 4 posts a real GL journal entry, and its guard "
        "compares sum(current_stock * cost_price) against account 1140, two "
        "figures that legitimately disagree under transfers, write-offs, PWC "
        "valuation and FX revaluation, so the 'difference' it posts is not an "
        "invariant. All four were moved to scripts/ops/repair_accounting_data.py "
        "with a real CLI, out of app/runtime/ where the location and a false "
        "docstring made it read like a live boot path. Run it deliberately: "
        "python -m scripts.ops.repair_accounting_data --tenant-id 1",
        tags=("deliberate-empty", "finance", "opt-in-only"),
    ),
)


ALL_SEED_SETS: tuple[SeedSet, ...] = PLATFORM_SEEDS + TENANT_SEEDS + LAZY_SEEDS + DELIBERATELY_UNSEEDED


def seed_sets_by_scope(scope: str) -> tuple[SeedSet, ...]:
    return tuple(s for s in ALL_SEED_SETS if s.scope == scope)


def expected_total_for_scope(scope: str) -> int | None:
    """Sum of fixed expected counts, or None if any member is deployment-shaped."""
    total = 0
    for s in seed_sets_by_scope(scope):
        if s.expected is None:
            return None
        total += s.expected
    return total
