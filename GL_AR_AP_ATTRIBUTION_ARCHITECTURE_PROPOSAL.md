# GL AR/AP Attribution Architecture Proposal

**Date:** 2026-12-03
**Repository:** D:/recovers/data/karaj/azad-uae (branch `main`, HEAD `0df0be7b`)
**Database:** postgresql+psycopg2://postgres@127.0.0.1:55434/azad_ops_audit

**Status:** Proposal only. No schema changes, migrations, or production modifications implemented.

---

## 1. Problem statement

`GLJournalLine.partner_id` (models/gl.py:514) is a FK to `partners.id` (shareholders). It is **never populated** for customer AR or supplier AP journal lines:

- `SaleService.create_sale` (services/sale_service.py:890-896) builds the AR debit line with no `partner_id` → defaults to NULL
- `PurchaseService.create_purchase` (services/purchase_service.py:438-443) builds the AP credit line with no `partner_id` → defaults to NULL

Customer and supplier attribution exists only **indirectly** via `GLJournalEntry.reference_type`/`reference_id` → `Sale`/`Purchase` → `customer_id`/`supplier_id`. There is no direct party column on AR/AP journal lines, so:

- `SELECT ... FROM gl_journal_lines WHERE partner_id = X` cannot find a customer's or supplier's lines
- `Customer.balance` and `Supplier.get_balance_base()` are cached sub-ledger attributes, not independently reconciled to GL
- No DB-level enforcement that an AR/AP line belongs to a specific party

This was confirmed by PA-01/PA-02 (10 passed, 2 intended-failure assertions) and by the recovered Wave 8 ADV-55 defect (customer sub-ledger under-credited by the exchange difference).

---

## 2. Alternatives evaluated

### Option 1 — Add nullable `customer_id` and `supplier_id` FKs to GLJournalLine

Add two new nullable foreign-key columns to `gl_journal_lines`:
- `customer_id` → `customers.id` (composite FK with tenant_id)
- `supplier_id` → `suppliers.id` (composite FK with tenant_id)

Populated on AR and AP posting paths respectively.

### Option 2 — Separate typed commercial-party attribution model

Introduce a new table (e.g., `gl_line_party_attribution`) with columns:
- `gl_journal_line_id` → `gl_journal_lines.id`
- `party_type` (`customer` / `supplier`)
- `party_id` → respective table
- `tenant_id` (composite with line)

One row per line-party association.

### Option 3 — Retain reference-based attribution; improve reliability where necessary

Keep the existing architecture (indirect via reference_type/reference_id → Sale/Purchase → customer_id/supplier_id). Add validation, indexes, and reconciliation guards without schema changes.

---

## 3. Comparison

| Criterion | Option 1 (customer_id + supplier_id columns) | Option 2 (separate attribution table) | Option 3 (reference-based, improved) |
|-----------|----------------------------------------------|---------------------------------------|--------------------------------------|
| Financial correctness | High — direct party on every AR/AP line | High — explicit party linkage | Medium — indirect, join-dependent |
| Tenant isolation | Strong — composite (tenant_id, customer_id/supplier_id) FKs | Strong — tenant_id on attribution rows | Weak — relies on application-level joins |
| Customer/supplier ID collisions | Eliminated — separate typed columns | Controlled — party_type discriminator | Risk — reports_query_service.py:164 already labels `Customer.id` AS `partner_id`, risking confusion with GL `partner_id` |
| Database integrity | Strong — FK constraints enforce referential integrity | Strong — FK to gl_journal_lines + party table | Weak — no constraint ties entry to party |
| Existing shareholder semantics | Preserved — `partner_id` untouched | Preserved — `partner_id` untouched | Preserved |
| Migration complexity | Moderate — add 2 nullable columns + composite FKs | Higher — new table, indexes, backfill | None |
| Historical data compatibility | NULL for legacy lines (acceptable) | NULL for legacy lines (acceptable) | Fully compatible |
| Reversal behavior | Reversal lines carry forward customer_id/supplier_id (gl.py:390 pattern) | Needs explicit reversal-row handling | Existing reversal behavior unchanged |
| FX adjustment attribution | FX lines can carry the originating customer/supplier | Same | Same as today (indirect) |
| Manual journal policy | Manual lines may leave both NULL (unattributed allowed) | Same | Same |
| Reporting and aging performance | Excellent — direct indexed lookup on party | Good — join required | Poor — multi-table join per query |
| Existing application compatibility | High — additive columns, no existing code breaks | High — additive table | High — no change |

### Recommendation: Option 1

Option 1 provides the smallest coherent solution that delivers reliable AR/AP subledger reconciliation. It adds direct, typed, tenant-isolated party attribution on the journal line itself, preserving all existing shareholder `partner_id` semantics.

---

## 4. Exact proposed implementation scope (Option 1)

### 4.1 Column definitions

On `gl_journal_lines` (models/gl.py), add two nullable columns after `partner_id` (line 514):

```python
customer_id = db.Column(
    db.Integer,
    db.ForeignKey("customers.id", ondelete="RESTRICT"),
    nullable=True,
    index=True,
)
supplier_id = db.Column(
    db.Integer,
    db.ForeignKey("suppliers.id", ondelete="RESTRICT"),
    nullable=True,
    index=True,
)
```

### 4.2 Foreign keys and tenant ownership

Both columns need **composite foreign keys** including `tenant_id` to prevent cross-tenant party assignment (matching the existing pattern at gl.py:462-473 for entry/account):

```python
db.ForeignKeyConstraint(
    ["tenant_id", "customer_id"],
    ["customers.tenant_id", "customers.id"],
    name="fk_gl_lines_tenant_customer_composite",
    ondelete="RESTRICT",
),
db.ForeignKeyConstraint(
    ["tenant_id", "supplier_id"],
    ["suppliers.tenant_id", "suppliers.id"],
    name="fk_gl_lines_tenant_supplier_composite",
    ondelete="RESTRICT",
),
```

### 4.3 Indexes

- Individual index on `customer_id` (for customer ledger lookups)
- Individual index on `supplier_id` (for supplier ledger lookups)
- Composite `(tenant_id, customer_id)` and `(tenant_id, supplier_id)` via the FK constraints above

### 4.4 Nullability and attribution rules

- Both columns **nullable=True**. Legacy/unattributed lines (manual journals, non-AR/AP entries) have both NULL.
- **Mutual exclusion rule:** A line may carry at most one of `customer_id` / `supplier_id` / `partner_id`. Setting more than one raises a validation error. This prevents ambiguous commercial-party attribution.
- `partner_id` (shareholders) remains untouched and is mutually exclusive with the two new columns.

### 4.5 Required AR/AP posting paths

**AR (SaleService.create_sale, services/sale_service.py:890-896):**
Add `customer_id=customer.id` to the AR debit line dict.

**AP (PurchaseService.create_purchase, services/purchase_service.py:438-443):**
Add `supplier_id=supplier.id` to the AP credit line dict.

**All other posting paths** (COGS, VAT, revenue, expense, etc.): leave both NULL (no commercial party).

### 4.6 Reversal propagation

Journal-entry reversal (models/gl.py:380-392) builds reversal line dicts from the original line. Add `customer_id` and `supplier_id` to the reversal line construction so reversed entries carry forward the same party attribution.

### 4.7 Legacy unattributed journal handling

Existing historical lines have `customer_id=NULL` and `supplier_id=NULL`. This is acceptable — they remain queryable via the existing indirect reference-based path. No backfill is required or performed.

### 4.8 Migration and rollback strategy

**Migration (not implemented in this phase):**
- `upgrade()`: `batch_alter_table("gl_journal_lines")` adding `customer_id`, `supplier_id` columns (nullable), composite FK constraints, indexes
- `downgrade()`: drop the composite FK constraints, indexes, and columns

**Rollback risk:** Low — columns are additive and nullable. No data loss on downgrade. Historical lines remain unattributed.

### 4.9 Required integration tests

Extend `tests/integration/business_scenarios/test_gl_partner_attribution.py`:
- PA-01b: assert `customer_id` is set on the AR debit line (not just `partner_id`)
- PA-02b: assert `supplier_id` is set on the AP credit line (not just `partner_id`)
- PA-03: mutual exclusion — a line cannot carry both `customer_id` and `supplier_id`
- PA-04: tenant isolation — a line cannot reference a customer/supplier from another tenant (composite FK enforcement)

---

## 5. Rejected alternatives rationale

**Option 2 rejected:** A separate attribution table adds a join for every AR/AP lookup, increasing query complexity without adding correctness beyond Option 1. It also requires handling reversal rows explicitly and creates a new table with its own lifecycle. Option 1's inline columns are simpler and perform better for reporting/aging.

**Option 3 rejected:** Retaining pure reference-based attribution does not solve the core problem — there is still no direct party column on GL lines, so `Customer.balance`/`Supplier.get_balance_base()` remain unreconciled to GL, and cross-tenant or misattributed parties cannot be prevented at the DB level. The ID-collision risk (reports_query_service.py:164 labeling `Customer.id` AS `partner_id`) remains.

---

## 6. Migration and historical-data risks

- **No data loss:** Columns are nullable and additive. Existing rows have NULL for both.
- **No backfill required:** Historical lines remain queryable via the indirect reference path.
- **Composite FK backfill:** No existing data violates the new FKs because the columns start NULL for all historical rows.
- **Application compatibility:** All existing code reads `partner_id`; the new columns are additive and unused by existing code until posting paths are updated.
- **Reporting queries:** `reports_query_service.py:164`'s `Customer.id.label("partner_id")` alias should be reviewed to avoid confusion with the new `customer_id` column, but this is a report-labeling concern, not a schema conflict.

---

## 7. Decision summary

**Recommended:** Option 1 — add nullable `customer_id` and `supplier_id` composite-FK columns to `GLJournalLine`, populated on the AR and AP posting paths, with mutual-exclusion against `partner_id`, reversal propagation, and no backfill of historical data.

**Not implemented:** No schema changes, migrations, or production modifications were made in this phase, per the stop condition.
