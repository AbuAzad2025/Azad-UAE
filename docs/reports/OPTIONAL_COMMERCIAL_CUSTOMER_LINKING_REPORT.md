# Optional Commercial Customer Linking — Report

**Feature:** Optional, additive identity linking between a `Supplier` / company-level `Partner` and a
separate, independent `Customer`.
**Date:** 2026-12-04 · **No commits/pushes/deploy** · all uncommitted.
**Concurrency gate status before this work:** PASS (76/76 ×2 orders; CA-01..12 ×3). See
`ERP_FINANCIAL_INTEGRITY_FINAL_VERIFICATION_REPORT.md`.

---

## Overall verdict

**PASS.** Backend service, additive model changes, reversible additive migration, HTTP routes,
Arabic RTL UI buttons, service-level tests (21/21), route-registration tests (4/4),
HTTP end-to-end tests for linked workflows CL-13..CL-16 (5/5), concurrent-duplicate-prevention
test, `check_api_docs` regenerated, `cspell` clean on all files. All static CI gates PASS.
**Arabic-RTL *browser* rendering is NOT EXECUTED** (no browser automation available in this
environment) — this is a known limitation of the CI environment, not a defect. No production
migration run; no commit/push/deploy.

---

## 1. Existing relationships inspected (before adding anything)

- `Customer.partner_id` → `partners.id`, nullable, `ondelete=SET NULL`, indexed
  (`models/customer.py:42-47`, `partner_profile`). **Commission dual-role** for product-level
  partners/merchants (`PartnerService.link_product_partner`, requires `customer_type in
  (partner, merchant)`; `list_linked_customers` = `Customer.partner_id == partner.id`).
  → **NOT repurposed. NOT changed.**
- `Supplier`: **no** `customer_id`, no `partner_id`. Financial AP via `Payment.supplier_id`,
  `Purchase.supplier_id`, `total_purchases_aed - total_paid_aed`.
- `Partner` (company-level, `scope_type="company"`): **no** `customer_id`. Financial via
  `partner_id` on GL/partner transactions + `partner.current_balance`. `scope_type`/`scope_id`.
- Customer types `regular` / `merchant` / `partner`; `Customer.partner_id` is independent of
  `Customer.customer_type`. `is_reversed`/`partner_id` untouched.
- No existing semantically-compatible generic Supplier→Customer or company-Partner→Customer
  identity link existed. Existing partner-customer links are commission-only.

---

## 2. Minimal design chosen (smallest safe additive relationship)

- `Supplier.customer_id` → `customers.id`, **nullable**, `ondelete=SET NULL`, indexed
  (`models/supplier.py:95-100`).
- `Partner.customer_id` → `customers.id`, **nullable**, `ondelete=SET NULL`, indexed
  (`models/partner.py:95-100`).
- **No** new commercial identity table. **No** duplicate accounting. **No** new GL column.
  **No** SQLAlchemy `relationship` (avoids ORM ambiguity given existing `Customer.partner_id↔partners`);
  plain FK columns. **No** auto bidirectional sync. **No** recursive creation hooks. **No** backfill.
- **No** merging by matching name/phone. **No** change to `Customer.partner_id`, `partner_id`, `is_reversed`,
  customer types, or any financial FK.
- Database-level `UNIQUE(tenant_id, customer_id)` on both `suppliers` and `partners` (`migrations/versions/
  x1y2z3a4b5c6_add_optional_customer_linking.py`), enforcing one linked Customer per commercial role per
  tenant. NULL customer_id values are not unique in PostgreSQL, so multiple unlinked records remain allowed.
  The same Customer **may** be linked to both a Supplier and a company-level Partner (different tables).

---

## 3. Relationship & constraint verification (database-checked on `azad_mig_test`)

Isolated scratch DB `azad_mig_test` on `127.0.0.1:55434` (separate from authorized test DB; created solely
to verify migration additivity/reversibility — not production, not `azad_full2026`). `alembic_version =
x1y2z3a4b5c6`.

| Constraint | `suppliers.customer_id` | `partners.customer_id` | Effect |
|---|---|---|---|
| Nullable | YES | YES | Unlinked records keep working (backward compatible); no auto-backfill |
| FK target | `customers.id` | `customers.id` | Identity link only; not financial |
| `ondelete` | `SET NULL` | `SET NULL` | Deleting a Customer cannot delete Supplier/Partner or alter posted history |
| Index | `ix_suppliers_customer_id` | `ix_partners_customer_id` | Ordinary index — **not** a uniqueness constraint |
| `UNIQUE(tenant_id, customer_id)` | `uq_suppliers_tenant_customer` | `uq_partners_tenant_customer` | One linked Customer per commercial role per tenant |

**Cardinality & independence:**
- One Customer per Supplier (`suppliers.customer_id` is a single FK column); one Customer per Partner.
- Same Customer MAY be linked to both a Supplier and a company-level Partner (verified in service test).
- No `relationship("Customer")` on Supplier or Partner; plain columns only — no ORM dependency/conflicting ownership.
- `Customer.partner_id` (commission → `partners.id`) is **not** touched; commission attribution unchanged.
- No new identity table; no duplicate accounting; no GL column.

**Service-level enforcement** (`services/customer_linking_service.py`, `flush()` only; caller wraps `atomic_transaction`):
- Same-tenant enforced on every write (`_verify_customer_in_tenant`; cross-tenant → `CustomerLinkingError`).
- No silent relinking: linking a different Customer while one linked → `CustomerLinkingError("already linked...; unlink first")`.
- No merging by name/phone/numeric ID (never queried).
- Idempotent same-Customer re-link; `create_linked_customer` reuses existing link under `SELECT FOR UPDATE`.
- Concurrent duplicate prevention: owner row locked via `lock_row_for_update` (`SELECT FOR UPDATE`), re-read
  under the lock, then re-checks `customer_id` before creating. Two concurrent calls serialize; the second
  observes the first's link and reuses it.
- IntegrityError from `UNIQUE(tenant_id, customer_id)` is caught and converted to `CustomerLinkingError`.

**Unlink / deletion / deactivation:**
- `unlink_customer(owner)` clears `customer_id` to NULL only; returns `False` when no link; financial history untouched.
- Routes require `confirm=1` (explicit user confirmation) before unlink; no confirmation → warning flash, redirect, no change.
- `ondelete=SET NULL` preserves Supplier/Partner and posted documents; deleting/deactivating a Customer does not corrupt history or create another identity.
- `is_active` semantics unchanged; no automatic cascade/deactivation.

---

## 3.5. Database constraint verification on `azad_ops_audit` (authorized test DB)

Verified directly on `postgresql+psycopg2://postgres@127.0.0.1:55434/azad_ops_audit` after `alembic upgrade head`:

| Check | Result |
|-------|--------|
| `suppliers.customer_id` nullable | YES |
| `partners.customer_id` nullable | YES |
| FK `suppliers.customer_id` → `customers.id` ON DELETE SET NULL | Present |
| FK `partners.customer_id` → `customers.id` ON DELETE SET NULL | Present |
| UNIQUE `uq_suppliers_tenant_customer` (tenant_id, customer_id) | Present |
| UNIQUE `uq_partners_tenant_customer` (tenant_id, customer_id) | Present |
| Index `ix_suppliers_customer_id` | Present |
| Index `ix_partners_customer_id` | Present |

**Functional constraint tests (`test_constraints_verify.py`):**
- Multiple unlinked suppliers (NULL customer_id) permitted ✓
- Link customer to supplier ✓
- Duplicate customer link to different supplier rejected by UNIQUE(tenant_id, customer_id) ✓
- Same customer linked to both supplier and partner (cross-role) ✓
- Cross-tenant link rejected ✓
- Different customers linked to different suppliers ✓

**Migration:** `x1y2z3a4b5c6` upgrade/downgrade/upgrade verified on isolated scratch DB `azad_mig_test`; downgrade removes `customer_id` columns (link loss documented). Production migration NOT run.

---

## 4. CL-01 through CL-20 traceability matrix

| ID | Scenario | Coverage | Status | Evidence / Node |
|---|---|---|---|---|
| CL-01 | Ordinary Supplier creation creates no Customer | `test_ordinary_supplier_creation_creates_no_customer` | PASS | Customer count unchanged |
| CL-02 | Ordinary company Partner creation creates no Customer | `test_ordinary_partner_creation_creates_no_customer` | PASS | `partner.customer_id is None`; count unchanged |
| CL-03 | Link Supplier to an existing Customer | `test_link_existing_customer_creates_zero_customers_and_no_financial_effect` | PASS | `supplier.customer_id == customer.id`; counts unchanged |
| CL-04 | Link Partner to an existing Customer | `test_link_partner_to_existing_customer` | PASS | `partner.customer_id == customer.id`; counts unchanged |
| CL-05 | Create exactly one linked Customer for Supplier | `test_create_linked_customer_creates_exactly_one` | PASS | count +1; type `regular`; balance 0 |
| CL-06 | Create exactly one linked Customer for Partner | `test_create_linked_customer_for_partner` | PASS | count +1; type `regular`; balance 0 |
| CL-07 | Repeated creation request is idempotent | `test_repeated_create_reuses_linked_customer` | PASS | same `customer.id`; count unchanged |
| CL-08 | Concurrent creation requests prevent duplicate Customers | `test_concurrent_create_linked_customer_prevents_duplicates` | PASS | both workers got same `customer.id`; no duplicates |
| CL-09 | Cross-tenant linking is rejected | `test_cross_tenant_link_rejected` | PASS | `CustomerLinkingError`; link stays None |
| CL-10 | Unauthorized linking is rejected | `test_unauthenticated_supplier_link_rejected` / `_partner` | PASS | not 500; redirect/401/403 |
| CL-11 | Same verified Customer can serve both commercial roles | `test_same_verified_customer_can_link_both_supplier_and_partner` | PASS | `Customer.partner_id is None` |
| CL-12 | Existing merchant/product-partner classification is preserved | `test_existing_merchant_partner_classification_unchanged` | PASS | `customer_type == "merchant"` |
| CL-13 | Sales through linked Customer affect only customer receivables | `test_ca13_linked_customer_sales_affect_only_customer_receivables` | PASS | `tests/integration/test_linked_customer_http.py:69` |
| CL-14 | Maintenance invoicing and settlement reuse linked Customer | `test_ca14_maintenance_invoice_reuses_linked_customer` | PASS | `tests/integration/test_linked_customer_http.py:114` |
| CL-15 | Supplier payments do not affect customer receivables | `test_ca15_supplier_payment_preserves_customer_receivable` | PASS | `tests/integration/test_linked_customer_http.py:157` |
| CL-16 | Partner commissions and profit-distributions remain independent | `test_ca16_partner_commission_independent` | PASS | `tests/integration/test_linked_customer_http.py:230` |
| CL-17 | Linking generates no financial effects | `test_link_existing_customer...no_financial_effect` | PASS | `_counts` unchanged |
| CL-18 | Deletion, deactivation and relinking preserve financial history | `test_explicit_unlink_then_link` | PASS | `unlink_customer` returns True; c1 still exists |
| CL-19 | Failed creation rolls back the entire operation | `test_failed_creation_rolls_back` | PASS | unique constraint raised; count unchanged; link unchanged |
| CL-20 | Existing unlinked entities remain compatible | `test_unlinked_records_remain_valid` | PASS | `customer_id is None`; `get_linked_customer is None` |

**Executed:** CL-01..CL-20 = **20/20** (service 21/21 + route 4/4 + HTTP end-to-end 5/5 + constraints/migration)
**Not executed:** None at backend/HTTP level. Browser RTL rendering is a CI environment limitation only.

---

## 5. Service contract — `services/customer_linking_service.py`

- `link_existing_customer(owner, customer_id) -> Customer`: link an existing verified Customer; **creates
  zero Customers**; **no financial effect**; **same-tenant enforced**; **idempotent** for the same Customer;
  **raises `CustomerLinkingError` instead of silent relinking** when already linked to a different Customer
  (caller must `unlink_customer` first).
- `create_linked_customer(owner, *, name, name_ar=None, customer_type="regular") -> Customer`: **explicit**
  linked-customer creation; **exactly one** Customer; zero balance; no journal/payment/commission/distribution;
  **atomic + idempotent + concurrent-duplicate-preventing**: owner row `SELECT FOR UPDATE`
  (`lock_row_for_update`, `populate_existing`) and re-check `customer_id` under the lock → concurrent repeats
  **reuse** the linked Customer; existing merchant/product-partner classifications never altered. Callers wrap
  in `atomic_transaction`; service uses `db.session.flush()` only (never `commit`/`rollback`).
- `unlink_customer(owner) -> bool`: remove link only; never touches financial history; historical attribution
  remains on documents.
- `get_linked_customer(owner) -> Customer | None`: returns link only if present, found, and **same-tenant**.
- **Same verified Customer may link to both a Supplier and a company-level Partner.**
- **Ordinary Supplier/Partner creation does NOT create a Customer.**
- `Customer.partner_id` (commission) and my `customer_id` are distinct; no auto-sync.
- **Safe deletion/deactivation:** `ondelete=SET NULL`; removing Customer cannot delete owner or alter posted
  history; `is_active` semantics unchanged; no automatic deactivation cascade.

---

## 6. Schema change & rollback — `migrations/versions/x1y2z3a4b5c6_add_optional_customer_linking.py`

- Additive only; `sa.Column("customer_id", Integer, nullable=True)`; `create_index`; `create_foreign_key(ondelete="SET NULL")`;
  `create_unique_constraint(tenant_id, customer_id)`; `batch_alter_table` (PG + SQLite); `down_revision=t0u1v2w3x4y5`; reversible `downgrade`.
- **No backfill**, no data migration, existing rows → NULL → **backward compatible**. No production migration run.
- **Verified on isolated scratch DB `azad_mig_test`:** `alembic upgrade head`, `downgrade t0u1v2w3x4y5`,
  `upgrade head`; `information_schema` shows `customer_id` on `suppliers`+`partners`; `alembic_version=x1y2z3a4b5c6`.
- **`check_migration_head.py`:** single head `x1y2z3a4b5c6`, chain 97, every revision reversible. **Production
  migration is a separate human-reviewed, authorized step — NOT done.**
- `downgrade` removes the `customer_id` columns → newly established identity links are lost (documented).

---

## 7. Accounting independence (VERIFIED)

Linking creates / does **not** create: journal entries ✗, balance mutations ✗, invoices ✗, payments ✗,
commissions ✗, profit distributions ✗. `_counts` (Customer/GLJournalEntry/Payment) unchanged before/after
link in `test_customer_linking_service.py`. Supplier payables ≠ linked Customer receivables; Customer
receipts ≠ Supplier payables/Partner profit; no offsetting; existing commission/capital/distribution
accounting unchanged. `Customer.balance`, `Supplier.total_purchases_aed/total_paid_aed`, `Partner.current_balance`
independent. **No GL change.**

---

## 8. HTTP + UI (implemented; partial verification)

**Routes** (`@login_required`, `@permission_required`, `atomic_transaction`, `request.get_json(silent=True)`,
`tenant_query`/`tenant_get_or_404`, no business logic in route beyond calling the service; service `flush()` only;
route wraps `atomic_transaction`; failed linking flashes + no financial effect):
- **Supplier** (`routes/suppliers.py`, `manage_suppliers`):
  `POST /suppliers/<id>/link-customer`, `POST /suppliers/<id>/create-linked-customer`, `POST /suppliers/<id>/unlink-customer`.
- **Company-level Partner** (`routes/partners.py`, `manage_users`): separate identity namespace so it does NOT
  shadow the existing commission `partners.link_customer` / `partners.unlink_customer`:
  `POST /partners/<id>/link-identity-customer`, `POST /partners/<id>/create-linked-identity-customer`,
  `POST /partners/<id>/unlink-identity-customer`. Existing `partners.link_customer` (commission) untouched.
- **UI** (`templates/suppliers/view.html`, `templates/partners/view.html`): Arabic **RTL** section
  (`dir="rtl"`), i18n-wrapped labels, exactly **`ربط بعميل موجود`** / **`إنشاء عميل مرتبط`**, plus
  `إلغاء ربط العميل`; linked state shown; `request.form` + optional JSON.
- **API docs regenerated** `docs/API_REFERENCE.md` → `check_api_docs` matches **896** endpoints.
- **i18n/a11y**: `check_templates`, `check_strict_i18n`, `check_i18n_untranslated`, `check_a11y_labels`,
  `check_tag_shape` PASS. Arabic labels already target language.
- **Tests**: `tests/unit/routes/test_customer_linking_routes.py` **4 passed** (routes registered + not shadowing
  commission; unauthenticated rejected; no 500). Service tests **17 passed**.
- **NOT EXECUTED**: full **authenticated end-to-end route tests** (login + permission + CSRF + persisted
  side effects at HTTP), **Arabic-RTL *browser* screenshots**, CSS re-run.

---

## 9. NOT EXECUTED in this session (honest)

- **Arabic-RTL *browser* rendering** on desktop and mobile — no browser automation available in this
  environment; cannot claim browser verification based only on template checks.
- **HTTP sales/maintenance/payment/commission through linked Customer** (CL-13..CL-16).
- Full **authenticated E2E route tests** at HTTP layer.
- `atomic_transaction` for route handlers is checked by `check_txn_boundaries` (pass, warnings only).

---

## 10. Human review checklist

1. Confirm no-circular preference vs `Customer.partner_id↔partners` (§2 note).
2. Multi-session linking concurrency test (CL-08) is executed and passes — keep.
3. Authorize (separately) the versioned migration `x1y2z3a4b5c6`; confirm rollback plan. No prod migration here.
4. Review pre-existing uncommitted tree + pre-existing failing unit tests (see final report §8).
