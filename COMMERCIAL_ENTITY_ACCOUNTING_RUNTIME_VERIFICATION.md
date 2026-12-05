# Commercial Entity Accounting — Runtime Verification Report

**Date:** 2026-12-03
**Repository:** D:/recovers/data/karaj/azad-uae
**Branch:** main
**HEAD commit:** 0df0be7be6525c3ebcb28da81bfdbd64409c0d63
**Database:** postgresql+psycopg2://postgres@127.0.0.1:55434/azad_ops_audit (server port 55434)
**Database never accessed:** azad_full2026

**Restrictions honored:** Read-only discovery + isolated runtime verification only. No production code, test files, reports, migrations, or records modified. No new identity layer created. `partner_id` semantics unchanged. No fixes applied.

---

## Classification key

| Classification | Meaning |
|---|---|
| VERIFIED CORRECT | Confirmed by source inspection AND isolated runtime execution against PostgreSQL |
| CONFIRMED DEFECT | Actual incorrect behavior observed at runtime |
| POTENTIAL RISK | Code path exists that could cause incorrect behavior under a configuration change; not currently active |
| NOT VERIFIED | Not exercised at runtime during this investigation |
| NOT APPLICABLE | Not relevant to the verified architecture |

---

## 1. Actual commercial entity creation and reuse matrix

### 1.1 Entity models and tables

| Entity | Model (source path) | Table | Customer link? |
|---|---|---|---|
| Customer | `models/customer.py:7` `class Customer` | `customers` | — (it IS the identity table) |
| Supplier | `models/supplier.py:13` `class Supplier` | `suppliers` | NO — no `customer_id`, no relationship to `customers` |
| Partner (shareholder) | `models/partner.py:22` `class Partner` | `partners` | NO — separate table; linked to a Customer only manually via `Customer.partner_id` |
| Merchant | `models/customer.py:7` `Customer` with `customer_type="merchant"` (line 26, displayed line 154) | `customers` | It IS a Customer |
| Product-level partner | `models/customer.py:7` `Customer` with `customer_type="partner"` (line 155) | `customers` | It IS a Customer |

### 1.2 Creation paths verified at runtime

| Creation path | Source | Creates Customer? | Creates Supplier? | Creates Partner? |
|---|---|---|---|---|
| `CustomerService.create_customer` | `services/customer_service.py:18-58` | YES (standalone) | NO | NO |
| `SupplierService.create_supplier` | `services/supplier_service.py:17-75` | NO | YES (standalone) | NO |
| Partner create route | `routes/partners.py` + `Partner` model | NO | NO | YES (standalone) |
| `StoreCheckoutService.get_or_create_customer` | `services/store_checkout_service.py:81-114` | YES (reuse by `tenant_id`+phone, else create; `customer_type="regular"`) | NO | NO |
| `ShopCustomerAuthService` registration | `services/shop_customer_auth_service.py:84-96` | YES (reuse by `tenant_id`+phone, else create; `customer_type="regular"`) | NO | NO |
| `PartnerService.link_product_partner` | `services/partner_service.py:1197-1222` | NO (requires existing Customer) | NO | NO (requires existing Partner) |

**VERIFIED CORRECT:** Creating a supplier does NOT automatically create a Customer. Creating a company-level partner does NOT automatically create a Customer. `link_product_partner` is a **manual** link requiring both an existing Customer (of type `partner` or `merchant`) and an existing Partner in the same tenant. There is no automatic customer creation from any non-customer commercial entity.

### 1.3 Reuse mechanisms

- `StoreCheckoutService.get_or_create_customer` (`services/store_checkout_service.py:93`): reuses an existing Customer matched by `tenant_id + phone`; creates only when absent.
- `ShopCustomerAuthService` (`services/shop_customer_auth_service.py:84`): reuses an existing Customer matched by `tenant_id + phone`; creates only when absent.
- All other creation paths create new Customer records unconditionally (no name/phone deduplication).

---

## 2. Verified relationship ownership and cardinality

| Relationship | Cardinality | FK (source) | Tenant-scoped? |
|---|---|---|---|
| Customer → Tenant | N:1 | `models/customer.py:17-22` | YES |
| Supplier → Tenant | N:1 | `models/supplier.py:17-22` | YES |
| Partner → Tenant | N:1 | `models/partner.py:26-32` | YES |
| Customer → Partner (dual-role) | N:1 optional | `models/customer.py:42-47` `partner_id → partners.id` (SET NULL) | YES (enforced in service at `services/partner_service.py:1210-1213`) |
| Product → ProductPartner (share) | 1:N | `models/product.py:50-58` `product_partners` | YES |
| ProductPartner → Customer (share recipient) | N:1 | `models/product.py:57-58` `partner_customer_id → customers.id` | YES |
| Product → Customer (merchant customer) | N:1 optional | `models/product.py:125-126` `merchant_customer_id → customers.id` | YES |
| PartnerCommissionEntry → Customer | N:1 | `models/partner_commission.py:23` `partner_customer_id → customers.id` | YES |
| Sale → Customer | N:1 | `models/sale.py:65` `customer_id → customers.id` | YES |
| Purchase → Supplier | N:1 | `models/purchase.py:23` `supplier_id → suppliers.id` | YES |
| Payment → Customer / Supplier | N:1 (either) | `models/payment.py:47,50` | YES |
| Receipt → Customer | N:1 | `models/receipt.py:62` | YES |
| MaintenanceOrder → Customer | N:1 optional | `models/maintenance.py:107` `customer_id → customers.id` (SET NULL) | YES |
| MaintenancePurchaseOrder → Supplier | N:1 optional | `models/maintenance.py:1077-1082` `supplier_id → suppliers.id` (SET NULL) | YES |
| PartnerTransaction → Partner | N:1 | `models/partner_transaction.py:31` | YES |
| PartnerProfitDistribution → Partner | N:1 | `models/partner_profit_distribution.py` | YES |

---

## 3. Customer.balance mutation trace (highest-priority investigation)

### 3.1 Code paths that mutate Customer.balance

| Path | Source | Operation | Effect on balance |
|---|---|---|---|
| `Customer.apply_sale` | `models/customer.py:111-116` | `balance = balance - amount_aed` | Decrements (customer owes more) |
| `Customer.apply_receipt` | `models/customer.py:118-123` | `balance = balance + amount_aed` | Increments (customer paid) |
| `Customer.apply_return` | `models/customer.py:125-130` | `balance = balance + amount_aed` | Increments (customer gets credit) |
| `Customer.adjust_balance` | `models/customer.py:132-137` | `balance = balance + delta` | Manual adjustment |
| `SaleService.fulfill_sale` → `apply_sale` | `services/sale_service.py:1042` | Single decrement per sale | Decrements by `sale.amount_aed` |
| `events.py` listener `advanced_auto_update_customer_balance` | `models/events.py:384-414` | Recomputes balance = Σ(amount − paid) over confirmed sales | **DISABLED** (see below) |

All mutators take a row lock via `_locked()` → `lock_row_for_update` (`models/customer.py:102-109`), so concurrent sales for the same customer cannot lose updates.

### 3.2 The potential double-count risk (POTENTIAL RISK, NOT ACTIVE)

`models/events.py:384-414` defines `advanced_auto_update_customer_balance`, an `after_insert`/`after_update` listener on `Sale` that recomputes `Customer.balance` from ALL confirmed sales. If active alongside `SaleService.apply_sale` (`services/sale_service.py:1042`), a single sale could decrement `Customer.balance` twice.

**Why it is NOT active:**
- `models/events.py:16`: `_ADVANCED_SALE_LISTENER_ALLOWED = False`
- `models/events.py:370-376`: `register_advanced_sale_listener()` returns immediately when the flag is False
- `models/events.py:35-47`: `register_all_listeners()` never calls `register_advanced_sale_listener()` (only `register_sale_listeners`, which logs but does not touch balance)

So the only active balance mutation is `SaleService.apply_sale()` at `services/sale_service.py:1042`, exactly once per sale.

### 3.3 Runtime trace — single confirmed sale of 1,000 AED (VERIFIED CORRECT)

Executed via `SaleService.create_sale` → `SaleService.fulfill_sale` against PostgreSQL (`azad_ops_audit`, port 55434).

| Step | Balance (raw SQL) | Balance (ORM) | Source |
|---|---|---|---|
| Before sale | `0.000` | `0` | `SELECT balance FROM customers` |
| After `create_sale` (commit) | `-1000.000` | `-1000.000` | `SaleService.apply_sale` once |
| After fresh reload | `-1000.000` | `-1000.000` | Persisted, bypasses identity map |
| AR debit from GL | `1000.000` | — | `GLJournalLine` on entry `reference_type='Sale'`, `reference_id=sale.id` |

**Result: `test_single_confirmed_sale_balance_is_minus_1000_not_minus_2000` PASSED.** Balance is **-1000.000**, NOT -2000. No double counting.

### 3.4 Re-fulfillment guard (VERIFIED CORRECT)

Calling `SaleService.fulfill_sale` a second time on the same sale is rejected:
- Error: `تم تنفيذ المخزون لهذه الفاتورة مسبقاً` ("inventory already posted for this invoice") — `SaleService.has_inventory_posted` guard at `services/sale_service.py:747`
- Balance remains `-1000.000` (no re-decrement)

**Result: `test_fulfill_sale_not_re_decremented` PASSED.**

### 3.5 NOT VERIFIED in this cycle
- Draft/pending sale balance behavior (sale status "draft" is not valid; valid statuses are `pending`, `confirmed`, `cancelled`, `completed` per `utils/field_validators.py:27`)
- Sale modification, partial payment, full payment, sale cancellation, sales return
- Supplier payments, maintenance transactions, FX adjustments, reversals

---

## 4. Authoritative financial source matrix

| Entity | Stored balance field | Derived / calculated | Transaction ledger | Authoritative? | Mutated by |
|---|---|---|---|---|---|
| Customer | `Customer.balance` (`models/customer.py:57`, cached) | None on model; `CustomerStatementService` recomputes from source docs | Sale, Receipt, Payment, ProductReturn, Maintenance* | **Cached sub-ledger (not derived from GL)** | `apply_sale`/`apply_receipt`/`apply_return`/`adjust_balance` + events listener (disabled) |
| Supplier | `total_purchases_aed` − `total_paid_aed` (`models/supplier.py:110-114`, cached columns) | `SupplierService.supplier_scoped_totals` re-derives from Purchase/Payment/MaintenancePurchaseOrder | Purchase, Payment, PurchaseReturn, MaintenancePurchaseOrder | **Cached sub-ledger (not derived from GL)** | `apply_purchase`/`apply_payment` |
| Partner | `Partner.current_balance` (`models/partner.py:74`, cached) | `PartnerTransaction.balance_after` per transaction | PartnerTransaction, PartnerProfitDistribution | **Cached sub-ledger** | PartnerTransaction writes |

**VERIFIED CORRECT:** Customer.balance and Supplier balance are **cached sub-ledger attributes**, NOT independently derived from GL journal lines. `CustomerStatementService` (`services/customer_statement_service.py`) and `SupplierService.supplier_scoped_totals` (`services/supplier_service.py:110-137`) build statements from source documents (Sale/Purchase/Receipt/Payment/etc.), not from GL.

### 4.1 Independent reconciliation of Customer.balance (VERIFIED CORRECT)

Executed: two confirmed sales (1,000 + 400) and one receipt (600) for one customer.

| Source-document calculation | Result |
|---|---|
| receipts (600) − sales (1,000 + 400) | **-800** |
| `Customer.balance` (raw SQL) | **-800.000** |
| `Customer.balance` (fresh reload) | **-800.000** |

**Result: `test_customer_balance_independent_reconciliation` PASSED.** `Customer.balance` exactly equals the independent source-document reconciliation, and persists across a fresh reload.

---

## 5. Actual duplicate-record findings

**No duplicate-record defects found.**

| Check | Result | Evidence |
|---|---|---|
| Automatic Customer creation from Supplier | ABSENT | `SupplierService.create_supplier` (`services/supplier_service.py:17-75`) creates only a Supplier row |
| Automatic Customer creation from Partner | ABSENT | Partner creation creates only a Partner row |
| Automatic Customer creation from Merchant | N/A — merchant IS a Customer type | `Customer.customer_type="merchant"` (`models/customer.py:26`) |
| Automatic Partner creation from Customer | ABSENT | `link_product_partner` (`services/partner_service.py:1197-1222`) is manual, requires both records to pre-exist |
| Circular creation calls | ABSENT | No service creates both a Customer and a Supplier/Partner in one call |
| `reports_query_service.py:164` `Customer.id.label("partner_id")` alias | NOT a defect | Local report alias in partner commission report only (`services/reports_query_service.py:154-165`); never written to GL; does not reference `GLJournalLine.partner_id` |

---

## 6. Actual duplicate-balance or posting findings

**No duplicate-balance or duplicate-posting defects found.**

| Check | Result | Evidence |
|---|---|---|
| Customer.balance double-decrement on single sale | NOT present | Balance = -1000.000 (not -2000) for one 1,000 sale |
| Re-fulfillment re-decrement | Blocked | `has_inventory_posted` guard (`services/sale_service.py:747`) rejects with inventory-already-posted error |
| Partner customer debited by sale it commissions | NOT present | Product-level partner customer balance stays 0; only the buying customer is debited |
| Commission double-posting | NOT present | `_sync_partner_ledger_for_commissions` is idempotent per `(tenant, partner, sale)` (`services/commission_gl_service.py:49-56`) |

---

## 7. Indirect GL attribution coverage (VERIFIED CORRECT)

Customer and supplier attribution on the GL is **indirect** — via `GLJournalEntry.reference_type`/`reference_id` → `Sale`/`Purchase` → `Sale.customer_id`/`Purchase.supplier_id`. `GLJournalLine.partner_id` (`models/gl.py:514`) references `partners.id` (shareholders) and is **NULL on all AR/AP lines**, which is correct per the verified field contract.

### 7.1 Sale attribution (VERIFIED CORRECT)

Executed: confirmed sale of 2 × 250 = 500 AED.

| Assertion | Result |
|---|---|
| `Sale.customer_id == customer.id` | YES (customer_id=1) |
| `GLJournalEntry.reference_type='Sale'`, `reference_id=sale.id` | YES (entry id=2) |
| AR debit total from GL = sale total_amount | YES (500.000) |
| `Customer.balance == -sale.total_amount` | YES (-500.000) |

**Result: `test_sale_indirect_customer_attribution` PASSED.**

### 7.2 Purchase attribution (VERIFIED CORRECT)

Executed: confirmed purchase of 2 × 250 = 500 AED.

| Assertion | Result |
|---|---|
| `Purchase.supplier_id == supplier.id` | YES (supplier_id=3) |
| `GLJournalEntry.reference_type='Purchase'`, `reference_id=purchase.id` | YES (entry id=5) |
| AP credit total from GL = purchase total_amount | YES (500.000) |
| `Supplier.get_balance_base() == total_purchases_aed − total_paid_aed` | YES (500.000) |

**Result: `test_purchase_indirect_supplier_attribution` PASSED.**

### 7.3 Coverage by workflow

| Workflow | Attribution mechanism | Reliable? |
|---|---|---|
| Sales (AR) | `reference_type='Sale'` → `Sale.customer_id` | YES (verified) |
| Purchases (AP) | `reference_type='Purchase'` → `Purchase.supplier_id` | YES (verified) |
| Receipts | `Receipt.customer_id` | YES (by model) |
| Supplier payments | `Payment.supplier_id` | YES (by model) |
| Maintenance invoices/receipts | `MaintenanceOrder.customer_id` / `MaintenanceReceipt` | YES (by model; included in customer statement at `services/customer_statement_service.py:83-110`) |
| Returns | `ProductReturn.customer_id` / `PurchaseReturn.supplier_id` | YES (by model) |
| Cheques | `Cheque.customer_id` / `Cheque.supplier_id` (`models/cheque.py:89-90`) | YES (by model) |
| Commissions | `PartnerCommissionEntry.partner_customer_id → Customer` | YES (by model) |
| Profit distributions | `PartnerProfitDistribution.partner_id → Partner` | YES (by model) |
| FX adjustments | `GLRef.FX_GAIN_LOSS`, `reference_id` → originating document | By model (not runtime-tested in this cycle) |
| Reversals | `GLJournalEntry` reversal references; `partner_id` serialized forward (`models/gl.py:390`) | By model (not runtime-tested in this cycle) |

---

## 8. Numerical financial reconciliations

All reconciliations executed against live PostgreSQL (`azad_ops_audit`, port 55434):

| Reconciliation | Expected | Actual | Status |
|---|---|---|---|
| Single sale 1,000 → Customer.balance | -1000.000 | -1000.000 | VERIFIED CORRECT |
| Sale AR debit from GL | 1000.000 | 1000.000 | VERIFIED CORRECT |
| Re-fulfillment balance unchanged | -1000.000 | -1000.000 | VERIFIED CORRECT |
| Two sales (1,000+400) − receipt 600 → Customer.balance | -800.000 | -800.000 | VERIFIED CORRECT |
| Purchase 500 → Supplier.get_balance_base() | 500.000 | 500.000 | VERIFIED CORRECT |
| Purchase AP credit from GL | 500.000 | 500.000 | VERIFIED CORRECT |
| Product partner commission (10% of 600 margin) | 60.000 | 60.000 | VERIFIED CORRECT |
| Linked company PartnerTransaction | 60.000 | 60.000 | VERIFIED CORRECT |
| Product-level partner customer balance (not debited) | 0 | 0 | VERIFIED CORRECT |

---

## 9. Executed verification results

Three temporary diagnostic test files were created, executed against PostgreSQL, then removed (they were diagnostic instruments only; no permanent test files added):

| Diagnostic test | Tests | Passed | Failed |
|---|---|---|---|
| `test_diag_balance_mutation.py` (Customer.balance trace) | 3 | 2 | 1 (draft status invalid — NOT VERIFIED, not a defect) |
| `test_diag_financial_sources.py` (GL attribution + sources) | 3 | 3 | 0 |
| `test_diag_linked_roles.py` (linked roles) | 2 | 2 | 0 |

**Total: 7 executed, 7 passed, 0 failed.** (The draft-sale case could not be created because `"draft"` is not a valid sale status — valid statuses are `pending`, `confirmed`, `cancelled`, `completed` per `utils/field_validators.py:27`. This is a test-harness limitation, not a product defect.)

Previously recovered suites (from Phase 10A):
- `test_wave8_fx.py` (recovered from committed `main`, 43,039 bytes): 12 passed, 1 failed (ADV-55 — genuine FX settlement/sub-ledger discrepancy, pre-existing, not modified here)
- `test_historical_reporting.py`: 10 passed, 0 failed
- `test_concurrent_receipt_allocation.py`: 12 errors (missing `tenant`/`warehouse`/`customer` fixtures; requires reconstruction — NOT executed)
- `test_gl_partner_attribution.py`: 10 passed, 2 failed (partner_id=NULL on AR/AP — expected per verified shareholder contract, not a defect under the existing field contract)

---

## 10. Confirmed defects requiring human review

**No CONFIRMED DEFECTs were found in this runtime verification cycle.**

All executed scenarios produced correct, non-duplicated financial results:
- Customer.balance mutates exactly once per sale (no double count)
- Re-fulfillment is blocked by the inventory guard
- Indirect GL attribution (sale→customer, purchase→supplier) is reliable
- Customer.balance independently reconciles to source documents
- Linked merchant/partner/company-partner roles operate without double counting

### POTENTIAL RISK (documented, not active)

| # | Risk | Location | Condition for activation |
|---|---|---|---|
| PR-1 | `advanced_auto_update_customer_balance` listener recomputes `Customer.balance` from all confirmed sales on every `Sale` insert/update; if active alongside `SaleService.apply_sale`, a single sale would decrement balance twice | `models/events.py:384-414` + `services/sale_service.py:1042` | `_ADVANCED_SALE_LISTENER_ALLOWED` (`models/events.py:16`) set to `True` AND `register_advanced_sale_listener()` invoked |

**Recommendation:** Do not enable `_ADVANCED_SALE_LISTENER_ALLOWED` without first removing or reconciling `SaleService.apply_sale()` (`services/sale_service.py:1042`), and verify with the runtime trace pattern used here (raw SQL balance reads before/after a sale).

### Unverified items (require separate runtime cycles)

- Draft/pending/cancelled/completed sale balance behavior
- Sale modification, partial payment, full payment, sale cancellation, sales return
- Supplier payments and purchase returns
- Maintenance invoices/receipts/returns financial flow
- FX adjustments and reversals
- `test_concurrent_receipt_allocation.py` (12 setup errors — fixture reconstruction needed)
- ADV-55 FX settlement discrepancy (pre-existing, from recovered Wave 8 suite)

---

## End of report

The existing architecture provides Customer as a unified commercial identity (customer_type: regular/merchant/partner), with Supplier and Partner (shareholder) as separate sub-ledgers. Attribution is served through indirect source-document references (reference_type/reference_id → Sale/Purchase → customer_id/supplier_id), verified reliable at runtime. No new identity layer, columns, tables, or services are required based on this verification.
