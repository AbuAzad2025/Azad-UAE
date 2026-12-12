# AZAD Engineering Guidelines

Internal development standards for the Azadexa codebase. All engineers contributing to this repository must follow these conventions.

> Full engineering standards are defined in [`docs/GRIMOIRE.md`](docs/GRIMOIRE.md).

---

## Change Scope Classification

Every change must be classified before implementation:

```text
tenant-scoped / branch-scoped / tenant-store-scoped / platform-owner-scoped / public
```

---

## Critical Rules

### Transaction Safety
- Every DB write MUST use `atomic_transaction` from `utils/db_safety.py`.
- Services use `db.session.flush()` only — NEVER `commit()` or `rollback()`.

### Tenant Isolation
- Every DB read/write MUST use `tenant_query()` or `apply_tenant_scope()` from `utils/tenanting`.
- Cross-tenant data exposure is a P0 security defect.

### Architecture Layers
- `routes/` — HTTP handlers only. No business logic. No direct DB queries.
- `services/` — Pure business logic. Zero imports from `routes/`.
- `models/` — ORM models + scoped helpers. No HTTP concepts.
- `utils/` — Pure utility functions. Stateless where possible.

### Input Validation
- Every `request.get_json()` MUST use `silent=True`.
- Guard `Decimal()` conversions with `str(data.get('field') or '0')`.

### Authentication
- `@login_required` for logged-in routes.
- `@permission_required('code')` for fine-grained access.
- `@owner_required` for owner panel routes.

---

## Code Style

- Python: follow existing patterns. No `# type: ignore`, `# noqa`, or commented-out code.
- CSS: use `/* purgecss start/end ignore */` for vendor/dynamic selectors.
- HTML: use explicit `{% if %}` blocks for enumerated attributes (`dir`, `lang`).
- JavaScript: prefer `const`/`let`, no `var`.

---

## Testing

- Tests in `tests/unit/routes/`, `tests/unit/services/`, `tests/unit/utils/`, `tests/unit/models/`.
- Mock at the route boundary, not inside services.
- Every new route needs a test file.

---

## Protected Systems — Do NOT Modify Casually

- Tenant filters and owner-only guards.
- Payment vault boundaries.
- Customer/supplier balance logic.
- GL debit/credit posting.
- Stock movement and warehouse cost logic.
- Public donation/package payment ownership.

---

## Git Workflow

- Commits follow conventional-commit style.
- Commit in logical, reviewable units and push to `origin/main`.

---

## Work State (verified 2026-12-09)

### CI — gates that are actually enforced
- Authoritative status lives in the Actions tab; a run id recorded here goes stale
  the moment anything is pushed, so it is deliberately not cited here. The last
  verified full run on `be5645e3` was green (every job, including coverage-report).
- `python scripts/lint/check_migration_head.py` → single head, chain len 99
  (`a4b5c6d7e8f9`, payment return attribution).
- Enforced inline budgets: `--max-static 50 --max-dynamic 21 --max-inline-scripts 174`
  (measured 50 / 21 / 174 — the script budget was explicitly accepted at 174 when
  four more pages gained inline bootstraps; it is no longer described as zero
  headroom. Lower a budget only in the commit that removes declarations).
- `check_utility_reachability.py` — fails when a page uses a utility class no
  stylesheet in its extends/include chain defines.
- `check_css_class_collisions.py` — @media-aware; fails when one bare class is
  defined twice at the same scope with disagreeing bodies. Baseline is empty.
- Coverage floor: `COVERAGE_FAIL_UNDER: 95` (measured 98.49% — raised from 85
  once every slice passed again, so the floor cannot be eroded one slice at a
  time).
- **Per-layer floors** (the `coverage-report` job): routes 98, services 97,
  models 99, utils 96, app 90 — restored to the documented values on 2026-11-21
  after the earlier ratchet down to 95/94/98/96/90.
  The global floor is blind to a layer eroding, because a layer is a small
  part of the total: routes are 28% of the statements, so a route layer at 90%
  would still leave the project above 95.
- **CI gate repairs (2026-11-21):** docs are no longer in `paths-ignore` (so a
  doc-only API-reference edit runs the drift gate); the test timeout is 120 min;
  `check_strict_i18n.py` names only `templates routes` (services literals are
  already Arabic and were silently excluded); the `coverage-report` job fails when
  fewer than 11 (PR) / 13 (main) coverage artifacts were combined; the `e2e`
  slice runs `tests/e2e_dry_run.py` explicitly; schema parity runs with
  `--require-migrated --indexes` (index drift is informational until the
  migration/model names are reconciled); and the three warning-level Grimoire
  rules use count-based baselines in `tests/unit/test_grimoire_compliance.py`
  instead of `pytest.xfail`, so a new violation fails and an improved count
  forces the baseline to be tightened in the same commit.
- `/api-docs/openapi.json` is generated from the live URL map for the `/api/*`
  namespace with the six curated schemas merged over it, and is restricted to
  admin roles outside development/debug.
- **The Lighthouse gate measures the median of 3 runs per URL**, not one run:
  `scripts/lighthouserc.json` sets `collect.numberOfRuns: 3` and
  `scripts/lint/report_lighthouse_scores.py` decides on the median run and on
  each category's median. One cold sample used to decide the whole gate and
  swung the same commit between 65 and 97. The floors did not move
  (performance 90, accessibility 90, best-practices 90, SEO 65) — a page that
  is slow in its median still fails. `docs/LIGHTHOUSE_GATE.md` has the
  measurements and the rule. **The open finding is closed**: every font is
  vendored under `static/fonts/` and served from the repository, so the
  landing page has no render-blocking third-party stylesheet any more
  (measured on the same machine: the landing page's median performance went
  from 91.0 to 95.0, its third-party font requests from 11 to 0, and no floor
  moved). `scripts/lint/check_font_assets.py` is the gate that keeps it true:
  every `@font-face` src resolves to a file in the repository, every vendored
  file is a real woff2, no stylesheet or template names a third-party font
  host, and every font stack keeps a generic fallback so a font that cannot be
  loaded degrades the type and never the text.
- **The CI red baseline is closed, and main is green again (run 42443216117 @
  139b2f1f): all 26 jobs pass — routes/services/utils/core/integration/
  models/scenarios-a/b/c/d/coverage-report — the first fully green run of the
  campaign after weeks of red since 911f8b94.**
  The backlog was repaired in three batches:
  - **6d3378c3** — the base family: test tenants had no provisioned GL chart
    while the resolver went fail-fast (`ENABLE_DYNAMIC_GL_MAPPING=True`), plus
    the statutory-VAT lock (fallback tenants resolve to PS-16) silently
    changing fixture totals (POS expected 75, now 78.75; a 0.175 AED drift in
    the period-close customer reconciliation because the test computed the
    customer payment with two-decimal rounding while the schema stores
    three). Fixtures now provision the chart at the right level
    (function-scoped ``sample_tenant`` with chart + concepts, the session-wide
    FK-anchor tenant id=1, unit ``sample_gl_accounts``, integration
    ``demo_tenant`` — all wrapped in ``without_tenant_scope()`` because the
    before_flush write guard sees a leaked active tenant as a cross-tenant
    INSERT otherwise), POS-style fixtures explicitly opt into
    enable_tax=False, and the LED delivery gap (LED-26/LED-27 never
    assigned; two month-end ledger routes added afterwards) was closed with
    LED-118..122 through the real routes (`test_wave8_ledger_part3.py`);
    `_ROUTE_COUNTS` for ledger 32→34.
  - **5e7ac517** — production fix for a live defect the suite found: a
    **tenant-wide admin** (no branch) posting a **cash/bank voucher** on a
    tenant whose only liquidity accounts are branch-scoped (every provisioned
    tenant — the branch-audit listener creates `1110-B<id>`/`1120-B<id>` per
    branch) could not post at all: the resolver picks the single candidate
    and the branch-aware posting validator then refuses it against
    ``branch_id=None``. ``GLService.get_default_liquidity_account`` answered
    *which* account but not *which branch* the entry had to carry, so the
    receipt/payment/refund paths rolled back on every cash voucher from a
    branchless poster. ``GLService.resolve_liquidity_branch()`` now returns
    the sole candidate's branch (the money has exactly one possible drawer);
    the receipt and payment paths stamp it on the document and the journal
    entry so all three agree. Multi-candidate tenants stay refused loudly,
    exactly as before. Wave12 scenarios pinned this: 3 failed in CI, green
    locally (100/100 wave12 + 154 payment unit tests) before the push.
  - **5e7ac517…139b2f1f** — the collisions the fixture change caused: unit
    tests inserted duplicate ``1130``/``6100`` etc. against the provisioned
    base chart (uq_gl_accounts_tenant_code ×8 models, plus ~31 services) —
    each now reuses the provisioned account or runs against a fresh factory
    tenant (the correct shape for "never-provisioned" cases); the session-wide
    anchor's provisioning moved under ``without_tenant_scope()``; the two
    weak mappers moved to ``services.gl_service.resolve_gl_account`` mocks;
    graphql ``CreateSale`` passes the customer tenant to the sequence.
    ``test_full_name_prefers_arabic`` renumbered to its own sandbox codes.
    **Coverage-report failed on the services floor in the same run**
    (96.97 < 97) — closed by pinning the new resolver paths
    (``TestResolveLiquidityBranch``, 11 tests, 112 passed in the file) —
    the floor restored without moving any budget or touching
    ``.coveragerc``.
  Alembic Round-Trip did not fire on these pushes (it is gated to
  migration-relevant changes; the Alembic graph gate inside Static quality
  passed every time).

### Statutory payroll, e-invoice and import levies (2026-11-09)
- **Statutory payroll is real.** `utils/country_tax.py` now carries the 2025 rates as one
  source of truth: NSSF PS 7%/9% (ceiling 18,800 / floor 1,880 ILS), Bituach Leumi +
  Mas Briut IL (employee 3.5% ≤ 7,522 / 12% ≤ 50,695; employer 4.51% / 7.60%),
  GOSI SA (post-2024-07-03: 10.25%/12.25%; before: 9.75%/11.75%; non-nationals:
  employer 2% hazards only; ceiling 45,000, floor 1,500), GPSSA AE (nationals only,
  Fed. Decree Law 57/2023: 11%/15%, ceiling 70,000, floor 3,000) and IL progressive
  income tax with 2.25 credit points at the published 2025 value. Withholdings are
  computed at the annual rate and withheld as 1/12 monthly; they persist on
  `payroll_transactions` (`income_tax_amount`, `social_insurance_amount`,
  `social_insurance_employer_amount`), the employer share is an extra expense, and
  the GL posts balanced (6220/6221 Dr, 2143/2144/2147 Cr, 2141 for manual deductions).
  `employees.is_national` (GOSI/GPSSA eligibility) exists and is on the add-employee
  form; `PayrollTransaction.net_salary` is now computed **after** statutory
  withholdings — wave-13/PS-fallback assertions were updated to match.
  Israel mandatory pension fund is *not* implemented (no verified rate table);
  Zakat and stamp taxes are out of scope; everything implemented is unit-pinned by
  `tests/unit/utils/test_country_tax_payroll.py`.
- **E-invoice artifacts are real and persisted.** `utils/einvoice_document.py` builds a
  UBL 2.1 statutory document (seller/buyer TRN, lines, VAT breakdown, totals, SHA-256)
  for PS/IL/AE/SA; KSA additionally gets the ZATCA simplified-invoice TLV QR
  (tags 1–6). Every posted sale creates/updates an `e_invoices` row inside the same
  transaction (`EInvoiceService.generate_for_sale` from `fulfill_sale`), and
  `/sales/<id>/einvoice.xml` (all countries) + `/sales/<id>/einvoice-qr.png` (KSA)
  serve it under the print route's guard. Government submission (ZATCA Phase-2 CSID,
  ITA allocation number, PMA/FTA access points) requires tenant credentials and is
  **not** claimed anywhere. Migration `b9c0d1e2f304` adds the table.
- **Import levies are wired.** `create_purchase(..., is_import=True)` applies the
  statutory customs default (PS 15 / IL 18 / AE 5 / SA 15) when the customs field is
  blank, and computes the excise amount from the imported products'
  `excise_category` (`tobacco`/`energy_drinks`/`soft_drinks`) at the country rates
  (AE/KSA: 100%/100%/50%; base = CIF + customs duty) into the new
  `purchases.excise_amount`, posted to the new `EXCISE_DUTY` concept (account 5304).
  `compute_import_levy_defaults` is shared by the service and the basket preview;
  explicit values always win; `excise_category` is on the product forms,
  `is_import` on the purchase form. GL account 5304 + `EXCISE_DUTY` concept; migration
  `a8b9c0d1e203`. Base chart = 118 accounts (`test_seed_manifest.py`).
- Payslip shows the statutory breakdown; `HR compute_net_salary` is documented as a
  pre-statutory estimator (the posted path deducts withholdings).

### Maintenance module — LIVE (tenant-scoped, own sub-ledger)
- **Migration `m3a4b5c6d7e8_maintenance_module`** is part of the chain (the current head is `a4b5c6d7e8f9`, 99 revisions). It
  creates the 12 maintenance tables, widens `ck_gl_account_mappings_concept_code`
  for the six maintenance concepts, widens `ck_stock_movement_type` for
  `maintenance` / `maintenance_return`, inserts the five maintenance accounts into
  every tenant that already has a chart, and installs the archive-only and
  append-only triggers (PostgreSQL and SQLite).
- **Its own sub-ledger, never the trade one:** `MAINTENANCE_AR` 1134,
  `MAINTENANCE_REVENUE` 4119, `MAINTENANCE_COGS` 5119, `MAINTENANCE_DEPOSIT` 2171,
  `MAINTENANCE_CASH_DIFFERENCE` 6560, `MAINTENANCE_AP` → 2110. The accounts are in
  `BASE_ACCOUNTS` (so every chart carries them) and the mappings live in the
  `maintenance` GL module, gated on the tenant's `enable_maintenance` flag.
- **The parts cost is the real cost.** Consumption goes through
  `StockService.create_movement` (locked `ProductWarehouseStock`, negative-stock
  guard, `current_stock` sync) and the cost is the warehouse's moving average
  (`ProductWarehouseCost`), written to `ProductCostHistory` for the audit trail;
  FEFO batch consumption applies when the tenant has batches enabled.
- **One close, one transaction.** `close_and_collect` consumes the parts, issues
  the invoice, takes the receipt and posts three balanced entries (parts cost,
  revenue, receipt) in the caller's `atomic_transaction`. A deposit is a
  liability credited to 2171 and is applied against the invoice (Dr 2171 /
  Cr 1134) when the order closes, so the receivable reconciles with the order's
  balance due. A return reverses the revenue, the tax and the parts cost
  together.
- **Only the close path may close an order.** `transition_status` refuses
  `closed` unless the close flow asks for it, so the status screen cannot close
  an order that was never invoiced and collected.
- **The warranty trail is append-only in the database**, not just in the service:
  PostgreSQL and SQLite triggers refuse an UPDATE or a DELETE on
  `maintenance_warranty_audit`.
- **The device registry is what makes the warranty check work.** Reception
  registers the device on the order (`POST /maintenance/<id>/device`,
  permission `maintenance_receive`); the identifiers must be unique per
  tenant, and the registration is itself an audit row. `is_under_warranty`
  means "not cancelled" — a warranty that simply ran out is EXPIRED, not
  VOID.
- **The module buys its parts too.** A maintenance purchase order names the
  supplier and the maintenance warehouse; receiving it puts the goods on the
  shelf at the supplier's cost, rebuilds the warehouse's moving average, and
  posts Dr INVENTORY_ASSET (net) / Cr MAINTENANCE_AP (gross) with the
  recoverable tax on VAT_INPUT. The tax is never capitalised into the
  stock — that would inflate the moving average every part is issued at.
- **The customer has one balance.** The maintenance receivable is its own
  account (1134), but `CustomerStatementService` carries the maintenance
  invoice and the maintenance receipt into the customer's statement, and
  the statement can be filtered to the maintenance movements alone.
- **A maintenance invoice is a sale for the tax authority.** The statutory
  UBL 2.1 document (and the KSA TLV QR) is produced by
  `EInvoiceService.generate_for_maintenance_invoice` inside the close
  transaction; the artifact hangs off `e_invoices.maintenance_invoice_id`,
  so the two ledgers never share a key.
- Six permissions are seeded: `manage_maintenance`, `maintenance_receive`,
  `maintenance_work`, `maintenance_close`, `maintenance_discount`,
  `maintenance_override_discount`. The two discount permissions are enforced
  in the service layer (only the service knows the amount): a line discount,
  the order-level discount and a price override all check the tenant's caps
  against the actor's permissions before the order is recalculated.
- **Serial tracking is now consistent across both ledgers.** ``SerialTrackingService.issue_serials``
  marks available serials as issued (status ``sold`` for a sale, ``issued`` for a
  maintenance job) and links them to the line; ``restore_serials`` puts them
  back on the shelf. Both ledgers store the serial numbers on their line, so
  the two agree on which physical unit went where. A product with no serials
  registered returns an empty list, and the quantity alone describes what was
  consumed.
- Proof: `tests/integration/test_maintenance_money_path.py` (the money path end
  to end against the database), `tests/unit/services/test_maintenance_*`,
  `tests/unit/routes/test_maintenance_routes.py`. `docs/MAINTENANCE_READINESS.md`
  records the module's scope and its known limits.
- **Three reports** answer the workshop's own questions: the revenue report
  (invoices, tax, outstanding), the parts-issued report (which part went into
  which job, and at what cost) and the warranty report (covered, expired,
  void, unknown).
- Migrations in the chain run to `a4b5c6d7e8f9` (99 revisions, single head); the maintenance migration is `m3a4b5c6d7e8`.

### Accounting & Schema Audit — COMPLETE (F-01…F-14 + 19 financial defects D-C1…D-C19)
- **Migration chain (single head):** `squash_001 → … → a4b5c6d7e8f9` (99 revisions); historical milestones include `b9c0d1e2f304`; `f6a7b8c9d012` payroll statutory columns + concept allow-list widening + account INSERTs for existing charts, `a8b9c0d1e203` excise/customs landed cost (`purchases.excise_amount`, `products.excise_category`, account 5304, `EXCISE_DUTY`), `b9c0d1e2f304` `e_invoices` table
  - verify the head with `python scripts/lint/check_migration_head.py` (single head, no dangling
    parent, every revision has a `downgrade()`) before trusting any value written here
  - `5e2b8f4a6c13` the eight tenant module flags (`enable_shipments`, `enable_campaigns`,
    `enable_partners`, `enable_fixed_assets`, `enable_donations`, `enable_warranty_tracking`,
    `enable_bank_reconciliation`, `enable_azad_platform`) — all `NOT NULL DEFAULT true`,
    because the postings those modules make happen on ordinary operations
  - `c3d9e1f7a204` the GL concept allow-list rebuilt from the model's own list, so the
    database and the model cannot drift apart again
  - `0c8596234965` product import jobs/templates (background import with rollback)
  - `d7e8f9a0b1c2` the GL concept allow-list widened for the fiscal-close concepts
    (`RETAINED_EARNINGS`, `REVENUE_CLOSING`, `EXPENSE_CLOSING`) and the landed-cost
    insurance leg (`INSURANCE_IN`), rebuilt from `GL_CONCEPT_CODES` again — add a new
    concept only with a new rebuild migration
  - `a7b8c9d0e1f2` changed 5% tenant VAT rates outside AE to the values in
    `utils/country_tax.py`; it could not distinguish an intentional 5% rate
    from a default. The statutory profile has since corrected Israel to 18%
    (`e2f3a4b5c6d7`, below); no other country value changed.
  - `c5d6e7f8a9b0` the GL concept allow-list widened for `INCOME_TAX_EXPENSE` /
    `INCOME_TAX_PAYABLE` (corporate income-tax provision, services/income_tax_service.py)
  - `f3e4d5c6b7a8` adds tenant invoice-profile fields; `2f8a0b4c9d31`
    copies existing invoice settings into empty fields only when exactly one
    active settings row exists, leaving conflicts and source data untouched.
  - `6a4b7c8d9e30` moves the full print/overlay profile onto tenants as the single
    source of truth. Adds every print column the templates read (guarded add-if-missing),
    carries the legacy alternate spellings forward (`footer_invoice_text_*` → `footer_text_*`),
    backfills from the **single** active invoice_settings row (never between ambiguous
    duplicates), drops the retired alias columns, and defaults fresh fields to the model's
    documented values for existing NULL rows. `invoice_settings` rows
    are never deleted.
  - `e2f3a4b5c6d7` raises IL tenants with `default_tax_rate = 17.00` to 18.00
    (statutory; Knesset, effective 2025-01-01). Downgrade is a deliberate no-op.
  - `e4506d215617` F-01/F-02: Receipt.sale_id, Shipment.sale_id + purchase_return_id (SET NULL)
  - `17fca8d581b2` F-06: sale.sales_rep_name; sales_rep_id SET NULL; effective_rep defaults to seller
  - `d9ce53ecac53` F-07: package_purchases.tenant_id (downgrade no-ops when owned by 313a)
  - `cdefc18af945` + `1c2195e00e66` F-08: gl_accounts.is_contra (1190/3300/5201 prime), 2122→asset/1100, +2999 Suspense
  - `5542ed4cd59f` D-L1-01: money precision 15,2→15,3 (card_payments/donations/payment_vault/wallets)
  - `dd28ea3aa6cc` D-C3: gl_journal_lines.explicit_account_allowed (honored by validate_entry)
  - `e2f7a5b3c9d4` integrations: nullable platform tenant on integration settings
  - `b1f4c7a92d60` Phase 1: 41 composite `(tenant_id, status|created_at|code)` indexes on the
    tables the query layer actually filters on — CONCURRENTLY, idempotent, schema-aware
    (skips a table whose shape does not match the models rather than aborting a deploy)
- **GL integrity fixes:** fixed_asset disposal→gl_post_or_fail (D-C3), payroll advances 1160→1170 (D-C4), expense delete→archive (D-C7), transfer_stock moves PWC valuation (D-C8), FX revaluation per-voucher with branch_id (D-C13), tolerance/quantize unified 0.001 (D-C12/D-C18), dynamic GL mapping fail-fast (D-C14), bounce-fee idempotency (D-C16)
- **COA deliberately kept postable:** 1130/1140/2110/2120/4100/5100/5150 remain is_header=false (engine posts directly via concepts)

### Tenant Isolation & RBAC
- `request.get_json(silent=True)` — 100% compliant (0 bare calls)
- `@owner_only`/`@company_admin_required` on ownership surfaces; public routes (login/health/docs/language) intended-public + rate-limited
- `SELECT FOR UPDATE` locks: document_sequence, POS cart/checkout, stock batch/stock (savepoint retry)
- IdempotencyKeys: payment_vault, POS, stock-sync, azad_platform_fee

### Frontend (Layer 3)
- `static/js/ai-sales.js`: inline `onclick` replaced with addEventListener (nonce-CSP-safe, no `${}` XSS)
- JS reachability 100% via `tests/templates/js_reachability_boost.html` + `tests/unit/test_js_reachability.py`
- 0 `var` usage; global `unhandledrejection` handlers in base-helpers.js/app.js

### First-Run Scripts (clean, idempotent, PG+SQLite via batch_alter_table)
- `scripts/ops/first_run_dev.py` — drops+recreates DBs, `flask db upgrade`, system_init, optional `--with-demo` (no seed-packages: SaaS packages are created by the platform owner from Owner panel `payment_vault/packages-management`)
- `scripts/ops/first_run_prod.py` — requires SECRET_KEY/DATABASE_URL/OWNER_PASSWORD, keeps data, no demo
- Both set CACHE_TYPE=null + RATELIMIT_STORAGE_URI=memory:// (no local Redis needed), cp1252-safe output
- Playwright auth state files now in `.gitignore` (generated by setup_test_users.py)

### Seeded Data — single source of truth
- `utils/seed_manifest.py` is the index of **every** seedable data set: scope
  (platform / tenant / lazy / deliberate), the seeder, the source file, and a
  row-count probe. Read it before adding a seed.
- `utils/seed_manifest_probe.py` supplies those probes (read-only COUNTs).
- `app/bootstrap.py` verifies the manifest on every boot, after seeding, and
  logs `UNDER-SEEDED` for any data set below its expected count. The manifest
  therefore cannot drift the way a prose claim in this file did.
- Current counts, asserted by `tests/unit/utils/test_seed_manifest.py`:
  **56 permissions / 17 roles / 3 currencies (ILS base, AED, USD) / 74 industry
  field definitions** (13 core + 61 across 12 industries) / 118 base GL accounts
  + 49 industry-extension accounts across 13 industries.
- Boot provisioning also covers storage paths and schema health
  (`app/bootstrap.py`); `AUTO_MIGRATE=1` lets a fresh database be migrated at
  boot instead of only reported.
- Deliberately **not** seeded, each with the reason recorded in the manifest:
  SaaS packages (owner owns pricing), tenant business tables (expense/product
  categories, departments, CRM stages, helpdesk categories, cost/profit centres,
  fiscal positions, customs taxes), accounting periods (created by close-month),
  exchange rates, units of measure and VAT rates (statutory rates are a code master
  in `utils/country_tax.py` — COUNTRY_TAX_PROFILES — not seeded rows).
- The boot never invents a credential. `utils/system_init._ensure_owner_user`
  plants the owner from `OWNER_PASSWORD` and raises rather than fall back to a
  default; `config.assert_production_sanity` enforces a 16+ char mixed password
  in production.

### Tenant document profile — single source of truth (print)
- **Every document reads one pinned tenant profile.** `Tenant` owns every fact a
  document shows (identity, bank, payment terms, footer, print presentation); nothing
  is entered twice and copies cannot drift.
- **`invoice_settings` is retired as a data source.** No code path seeds, creates or
  selects an active settings row for a document. `6a4b7c8d9e30` backfills the
  print/overlay columns onto tenants (guarded add-if-missing), backfills values only
  from a tenant's single active settings row (ambiguous rows untouched, never guessed),
  carries the legacy `footer_invoice_text_*` spellings forward into `footer_text_*`,
  then drops the retired columns. Rows in `invoice_settings` are never deleted.
- **Read path:** `utils/invoice_profile.py::resolve_print_profile` builds a transient
  `EffectiveInvoiceSettings` snapshot — attribute namespace matches the retired row so
  templates render unchanged. `build_invoice_settings_snapshot(tenant, source_settings=None)`
  does the same explicitly; render never mutates. The snapshot never joins the session.
- **Integration boundary:** `services/invoice_profile_service.py` — `resolve_print_profile`,
  `get_company_print_context`, `save_print_profile`, `save_print_overlay`. Owner panel
  (`/owner/invoice-settings`), `/printing/settings` and every document route call it; nothing
  else touches the legacy settings row. `save_print_profile` writes the submitted form
  straight onto the tenant (booleans cast to bool; blank strings clear; omitted keys kept).
- **Legacy compatibility is read-only:** `InvoiceSettings.get_active(...)` returns the
  transient snapshot; `InvoiceSettings.to_dict()` stays for tests/templates. No automatic
  seeding is wired anywhere (the boot seed manifest records `invoice_settings` as
  `seeder=None`, `scope="lazy"`, `at_most 1 per tenant`, probe retained to flag
  duplicate legacy rows before they are dropped).
- **Templates:** `owner/tenant_create.html` / `tenant_edit.html` post `footer_text_ar/en`;
  `owner/invoice_settings.html` posts the unified field set into `owner.invoice_settings`.
- Statutory VAT/invoice sources (PS 16 / IL 18 / AE 5 / SA 15, `utils/country_tax.py` —
  IL corrected to 18% effective 2025-01-01 by the Knesset): the tax rate is taken from the
  country profile on the server; the tax settings UI reads it via `statutory_rates`
  injected by `routes/owner/settings.py`; no JS hardcodes a rate.
- **A statutory rate is never private to one module (audit follow-up)** — the localization
  strategies (PS/KSA/UAE) carried their own copies of the same 16/5/15 and would have
  drifted exactly the way IL did from 17 to 18. All four strategies now read
  `utils/country_tax.vat_rate_for_country`, pinned by
  `tests/unit/utils/test_localization_registry_assurance.py::test_every_strategy_rate_is_sourced_from_country_tax`.

### Verification policy — CI is the gate, not the local machine
- **Do not run the full local test suite.** A single unit slice takes 10-40
  minutes here and CI runs the same slices in parallel across PG 15/16/17 in
  about the same wall clock as one slice. Locally, a slice is strictly slower
  than just pushing and reading the result.
- Run locally **only** the handful of tests covering the lines just edited
  (a single file, seconds to a couple of minutes). Everything else: push, then
  `gh run watch`.
- The local gates that stay worth running are the *lint* scripts, because they
  finish in seconds and they are the ones that catch real defects:
  ruff, mypy, the ten `scripts/lint/check_*.py`, and cspell.
- When CI reports a failure, read the job log and fix it — do not reproduce it
  locally first. `gh run view <id> --job <id> --log-failed` is the fastest path
  to the actual assertion.

### Scenario Waves — and the gates `ruff` does not run
- **Waves 7-16 are delivered** (`delivered=True` in
  `tests/integration/business_scenarios/scenario_catalog.py`): wave 7 OWN/PKG/BAK/MON,
  wave 8 LED/ADV/TRE/EXP/RPT/BUD, wave 9 SAL/CRM/CUS/QOT, wave 10 WHS/PRD/PUR,
  wave 11 POS, wave 12 PAY/CHQ, wave 13 HR, wave 14 MKT/AI/PRJ, wave 15 SHOP/PUB,
  wave 16 SET/USR/API/HOM.
  The catalogue's per-wave budget is enforced by
  `tests/unit/test_scenario_catalog.py` — a wave is only honest once its
  `delivered` flag is set, and the flag is what the gate reads.
- **The whole plan is delivered.** Every wave's domains meet their budget, so
  the per-domain gate now covers the entire catalogue — and the gate also
  fails when a wave *meets* its budget but is not flagged `delivered`, which
  is what let waves 9 and 12 sit complete and ungated for two releases.
- **The coverage floor hides behind the other jobs.** `COVERAGE_FAIL_UNDER: 95` is
  computed from the *combined* `.coverage` files every slice uploads. A slice that
  fails its tests never produces its data file, so one red test job silently
  drops ~8k statements out of the report and the floor then fails with a
  misleading number (observed: 71.42% while the code was at 98.52% the day
  before). Read the combine line in the `coverage-report` log before believing
  the percentage: `Combined 8 files` is healthy, `Combined 4 files` means four
  slices died upstream. Fix the failing slices; do not touch `.coveragerc`.
- **`ruff check` is not the static gate.** CI's *Static quality* job runs
  **mypy**, **fourteen** lint scripts, and a generated-docs comparison. Waves 8,
  QOT, SAL and CUS each passed the whole local `business_scenarios` suite and
  still failed CI, every time in that job. Run the whole list before calling a
  wave done — the complete list, copied from `.github/workflows/ci.yml`:
  `ruff check .` · `ruff format . --check` ·
  `mypy . --ignore-missing-imports --no-error-summary --explicit-package-bases` ·
  `check_templates.py` · `check_strict_i18n.py templates routes` (services literals are
  already Arabic and are intentionally out of scope) ·
  `check_i18n_untranslated.py` · `report_catalogue_health.py` · `check_migration_head.py` ·
  `check_txn_boundaries.py` · `check_service_side_effects.py` · `check_tag_shape.py` ·
  `check_a11y_labels.py` · `check_inline_assets.py --max-static 50 --max-dynamic 21
  --max-inline-scripts 174` · `check_utility_reachability.py` ·
  `check_css_class_collisions.py` · `check_font_assets.py` · `check_api_docs.py` ·
  `cspell` over templates + static JS.
  (`check_strict_i18n.py` lives in `scripts/lint/` with the other gates.)
- **The last three are the ones that get forgotten.** They live past the point
  where the log stops naming them, `check_api_docs.py` compares
  `docs/API_REFERENCE.md` against the live url_map — so *changing a permission
  string on a route* invalidates a committed document — and the first two are CSS
  gates that never touch Python at all. Regenerate with
  `python scripts/lint/generate_api_reference.py`.
- **A gate list is only as good as the job it was copied from.** Read the
  workflow rather than trusting a summary, including this one.
- Two of those gates **mask each other**: cspell and the i18n gates run *after*
  mypy in the same job, so a mypy failure hides every later step. Fixing one gate
  can reveal the next defect that had been queued behind it — mine did, twice.
- `check_architecture` style gates (`test_grimoire_compliance.py`) scan only
  **module-level** imports. `services/` twice hid `from flask import abort` inside
  a function body, so it passed a rule it was violating. Grep for the import
  anywhere in `services/`, not just at the top.
- **The scenario suite is split across four CI jobs** (`scenarios-a` … `scenarios-d`),
  because one job for `tests/integration/business_scenarios/` was the build's
  critical path at ~90 minutes. The split uses brace globs, so
  `tests/unit/test_scenario_slices.py` checks that every scenario file lands
  in exactly one slice — a file that matches no slice is not slow, it is
  *absent*, and a scenario that never runs reports nothing at all.
- **`/auth/login` refuses to switch users while a session is open.** A scenario
  that needs two actors has to log the first one out first, or the second login
  is a no-op and the guard under test is never exercised by the actor it was
  written for.
- **`Role.slug` and `Role.name` are 50 characters wide.** A scenario that names
  a role after the permission set it grants will overflow the column; the
  wave-14 AI suite gives every role a short unique suffix instead.
- **A blueprint behind a feature flag answers 403 even to a user who has the
  permission.** The store admin is behind the tenant's `enable_store` column
  (`utils/feature_guards.install_feature_gate`), and the storefront is behind
  the platform's `SystemSettings.enable_ecommerce`; a scenario that expects
  either to answer has to switch the flag on first.
- **The session timezone is pinned to UTC** (`config.py` sets
  `-c timezone=UTC`; the test config does the same). The models store
  UTC-aware instants into naive columns, so the session decides what actually
  lands in the column, and revision `f3a9c1e5b2d8` reads the legacy values
  back as UTC — without the pin, every timestamp in a populated database moves
  by the server's UTC offset on upgrade, and a row near midnight moves to a
  different accounting day. `scripts/ops/verify_migration_preserves_data.py`
  proves the chain preserves the data on a populated database.
- **A scenario that flips a switch has to put it back.** The request and the
  test share one session, so a switch flipped inside a scenario is committed
  and leaks into every suite that runs after it — the wave-15 shop suite broke
  the wave-3 storefront gate exactly that way. The same applies to the
  platform vault: whoever creates it must open it with the password the other
  suites use, or every later suite finds a vault it cannot unlock.

### Production-readiness findings — resolved, with the evidence
The proofs below are in the tree and green. The fiscal-year period dating and
the open-item FX revaluation are both fixed and pinned by green tests (no
xfail remains in those files).
- `tests/integration/test_sales_concurrency_load.py` — no oversell, no double
  charge, the ledger balances under 30 concurrent writers. **Fixed:**
  `utils/helpers.py` now generates numbers through
  `DocumentSequenceService.next_number()` (its `SELECT FOR UPDATE` row lock)
  and the legacy fallback uses `with_for_update(of=model)`;
  `services/pos_checkout_service.py` updates turnover with atomic
  `UPDATE … SET col = col + ?` SQL instead of Python read-modify-write, so
  the drawer reconciliation no longer loses updates.
- `tests/integration/test_period_close_reconciliation.py` — 300 invoices, 878
  entries, closed through the real route: the trial balance, the AR/AP
  controls, both VAT accounts and the inventory account reconcile to the cent.
  **Fixed:** a supplier credit note against a VAT bill now posts
  balanced — `models/purchase_return.py`
  `calculate_totals(recalculate_tax=False)` preserves the total the service
  set (`inventory_credit + tax`), pinned by
  `test_purchase_return_against_a_vat_bill_is_refused` (now asserts the
  balanced posting). **Fixed:** the fiscal-year close posts its closing entry
  on the first day of the new fiscal year — the only date in range that is
  open by definition, since all twelve periods of the ending year are closed
  before the close runs. The trial balance stays balanced and the gross
  grows by the closing amount; pinned by
  `test_the_books_reconcile_to_the_cent` (green end-to-end through the route).
- `tests/integration/business_scenarios/test_wave8_fx.py` (ADV-49…ADV-60) —
  **Fixed:** the settlement unwind posts
  (`revalue_sale_at_settlement` in `models/sale.py`,
  `revalue_purchase_at_settlement` in `models/payment.py`), and
  `revaluate_open_items` now has a production caller: the month-end route
  `POST /ledger/fx-revaluation` (`manage_ledger`, idempotent per `YYYY-MM`
  via `skipped_existing_period`). LED-122 pins the route behaviour through
  the HTTP layer end-to-end against a planted FX move; the fiscal-year-close
  dating is pinned by `test_the_books_reconcile_to_the_cent`.
- `docs/AUDIT_CHART_OF_ACCOUNTS.md` — 5 P0, 8 P1, 6 P2 in the chart of
  accounts and the concept mapping. The sharpest one was that under the
  production default `ENABLE_DYNAMIC_GL_MAPPING=True`, 19 concepts the services
  post had no mapping row, so those postings were refused — and CI forced the
  flag to `False`, so the whole scenario suite proved a configuration
  production does not run. **That is now fixed and the flag is on:**
  - the nine module flags exist on the `Tenant` model (migration `5e2b8f4a6c13`);
  - the concepts that had no mapping row have one, and
    `CAMPAIGN_DISCOUNT_REVERSAL` — which `services/return_service.py` posts and
    no list knew — is a concept (`models/_constants.py`);
  - the database's allow-list is rebuilt from the model's own list (migration
    `c3d9e1f7a204`), so the two cannot drift apart again;
  - a posting that names **only an account code** falls back to that account;
    a posting that names a **concept nobody mapped** is still refused, which is
    the rail of the feature;
  - `services/stock_service.py` provisions the chart **before** it resolves a
    concept (it resolved first and provisioned after, so a tenant with no chart
    answered 500), and reads `.code` off the `GLAccount` the resolver returns
    (it read `.account_code`, which is the mapping's attribute, so the generic
    handler turned it into "dynamic mapping failure" and every stock posting
    failed);
  - `models/fixed_asset.py` posts a disposal with the branch of the bank
    account it uses, and `1180` is a postable leaf rather than a header over
    accounts that do not exist;
  - the scenario conftest provisions its tenant, the way the unit conftest's
    `sample_gl_accounts` already did.
  Measured: with the flag on, the ten previously-red scenario files are
  **227 passed / 1 xfailed** (the xfail is the FX finding below), and the
  unit services and models layers are green.

### Files Modified (Wave 9 session)
- `models/{gl,receipt,shipment,sale,payment,cheque,warehouse,fixed_asset}.py`
- `models/gl_account_registry.py` (is_contra, 2122→asset, +2999)
- `services/{gl_tree_builder,gl_service,gl_posting,advanced_journal_manager,gl_account_resolver,stock_service,sale_service,payment_service,shipment_service,payroll_service,cheque_service,fx_revaluation_service,bank_reconciliation_service,print_service}.py`
- `routes/{public,printing,expenses}.py`
- `migrations/versions/` 8 new revisions (see chain above)
- `tests/unit/{routes,services,models,utils,forms,app}/` — coverage boosts + audit-adopted tests
- `scripts/ops/first_run_{dev,prod}.py`, `.gitignore`, `.bandit.yml`
- `tests/integration/business_scenarios/test_wave9_{quotations,sales,customers,crm}.py`
- `services/{quotation,shipment,ai_training}_service.py` (dropped `flask.abort`)
- `utils/i18n.py`, `templates/payment_vault/report_pdf.html`, `routes/payment_vault.py`
- `scripts/lint/.cspell.json`
