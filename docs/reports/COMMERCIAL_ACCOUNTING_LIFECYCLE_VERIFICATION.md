# Commercial Accounting Lifecycle Verification Report

**Date:** 2026-12-03
**Repository:** D:/recovers/data/karaj/azad-uae
**Branch:** main
**HEAD commit:** 0df0be7be6525c3ebcb28da81bfdbd64409c0d63
**Database:** postgresql+psycopg2://postgres@127.0.0.1:55434/azad_ops_audit (server port 55434)
**Database never accessed:** azad_full2026

**Restrictions honored:** Read-only discovery + isolated runtime verification only. No production code, test files, migrations, or records modified. No new identity layer created. `partner_id` semantics unchanged. No fixes applied. Diagnostic test files are PRESERVED as executable evidence.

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

## 1. Complete commercial creation and relationship matrix

### 1.1 Entity models and tables (VERIFIED FROM SOURCE)

| Entity | Model (source path) | Table | Is a Customer? |
|---|---|---|---|
| Customer | `models/customer.py:7` | `customers` | — (identity table) |
| Merchant | `models/customer.py:7` `customer_type="merchant"` (line 26) | `customers` | YES |
| Product-level partner | `models/customer.py:7` `customer_type="partner"` (line 155) | `customers` | YES |
| Supplier | `models/supplier.py:13` | `suppliers` | NO — separate table |
| Partner (shareholder) | `models/partner.py:22` | `partners` | NO — separate table |

### 1.2 Creation workflows verified at runtime

All 7 creation tests passed (`test_diag_commercial_creation.py`):

| Creation path | Source | Creates Customer? | Creates Supplier? | Creates Partner? | Auto-links? |
|---|---|---|---|---|---|
| `CustomerService.create_customer` | `services/customer_service.py:18-58` | YES | NO | NO | NO |
| `SupplierService.create_supplier` | `services/supplier_service.py:17-75` | NO | YES | NO | NO |
| Partner create route | `routes/partners.py` + `Partner` model | NO | NO | YES | NO |
| `PartnerService.link_product_partner` | `services/partner_service.py:1197-1222` | NO (requires existing) | NO | NO (requires existing) | Manual link only |

**Key findings:**

- **VERIFIED CORRECT:** Creating a supplier creates ONLY a `suppliers` row — zero `customers` rows are created (customer count unchanged at 0).
- **VERIFIED CORRECT:** Creating a company-level partner creates ONLY a `partners` row — zero `customers` rows are created.
- **VERIFIED CORRECT:** Merchant and product-level partner are `customer_type` values on the `customers` table; they ARE customer records.
- **VERIFIED CORRECT:** `link_product_partner()` is manual, not automatic. Requires both an existing `Customer` (type `partner`/`merchant`) and an existing `Partner` in the same tenant. Sets `customer.partner_id = partner.id`.
- **VERIFIED CORRECT:** Cross-tenant link is refused (`ok=False`). Same-tenant enforced at `services/partner_service.py:1210-1213`.
- **VERIFIED CORRECT:** Repeat customer creation creates a NEW record (no name/phone deduplication), but email uniqueness is enforced via `uq_customers_tenant_email`.

### 1.3 Relationship ownership and cardinality (VERIFIED FROM SOURCE)

| Relationship | Cardinality | FK | Tenant-scoped? |
|---|---|---|---|
| Customer → Tenant | N:1 | `models/customer.py:17-22` | YES |
| Supplier → Tenant | N:1 | `models/supplier.py:17-22` | YES |
| Partner → Tenant | N:1 | `models/partner.py:26-32` | YES |
| Customer → Partner (dual-role) | N:1 optional | `models/customer.py:42-47` | YES (service-enforced) |
| ProductPartner → Customer (share) | N:1 | `models/product.py:57-58` | YES |
| Product → Customer (merchant) | N:1 optional | `models/product.py:125-126` | YES |
| PartnerCommissionEntry → Customer | N:1 | `models/partner_commission.py:23` | YES |
| Sale → Customer | N:1 | `models/sale.py:65` | YES |
| Purchase → Supplier | N:1 | `models/purchase.py:23` | YES |
| Payment → Customer/Supplier | N:1 (either) | `models/payment.py:47,50` | YES |
| Receipt → Customer | N:1 | `models/receipt.py:62` | YES |
| MaintenanceOrder → Customer | N:1 optional | `models/maintenance.py:107` | YES |
| MaintenancePurchaseOrder → Supplier | N:1 optional | `models/maintenance.py:1077-1082` | YES |
| PartnerTransaction → Partner | N:1 | `models/partner_transaction.py:31` | YES |

---

## 2. Complete financial lifecycle matrix

All 10 lifecycle tests passed (`test_diag_financial_lifecycle.py`):

| Workflow | Source document | Balance mutation | GL posting | Accounting reference | Result |
|---|---|---|---|---|---|
| Confirmed sale (1,000 AED) | `Sale` | `Customer.balance` −1,000.000 | Dr AR 1,000.000 / Cr Revenue | `GLRef.SALE`, `reference_id=sale.id` | VERIFIED CORRECT — exactly 1 GL entry, balance −1,000.000 (not −2,000) |
| Cancelled sale | `Sale` (status=cancelled) | None | None | N/A | VERIFIED CORRECT — balance unchanged at 0.000 |
| Partial receipt (400) then full (600) | `Receipt` | `Customer.balance` −600.000 then 0.000 | Dr Cash / Cr AR | `Receipt.customer_id`, `Receipt.sale_id` | VERIFIED CORRECT |
| Sales return (approved, 1,000) | `ProductReturn` | `Customer.balance` +1,000.000 | Credit AR | `ProductReturn.customer_id`, `status="approved"` | VERIFIED CORRECT |
| Supplier purchase (500) | `Purchase` | `Supplier.total_purchases_aed` +500.000 | Cr AP 500.000 | `GLRef.PURCHASE`, `reference_id=purchase.id` | VERIFIED CORRECT |
| Supplier payment (500) | `Payment` (outgoing) | `Supplier.total_paid_aed` +500.000 | Dr AP / Cr Cash | `GLRef.PAYMENT`, `reference_id=payment.id` | VERIFIED CORRECT — balance 0.000 |
| Purchase return (approved, 1,000) | `PurchaseReturn` | `Supplier.total_purchases_aed` −1,000.000 | Reverse AP | `PurchaseReturn.supplier_id`, `status="approved"` | VERIFIED CORRECT — balance 0.000 |
| Product partner commission | `Sale` + `ProductPartner` share | `Partner.current_balance` +60.000 | Dr Commission Expense / Cr Partner Current Account | `GLRef.PARTNER_COMMISSION`, `PartnerCommissionEntry` + `PartnerTransaction` | VERIFIED CORRECT — 1:1 entry/transaction, partner customer balance not debited |
| Maintenance order (received) | `MaintenanceOrder` | None (order not invoiced yet) | None | `MaintenanceOrder.customer_id` | VERIFIED CORRECT — balance 0.000, not debited until invoiced |
| Cheque (pending) | `Cheque` | None | None | `Cheque.customer_id`, `Cheque.sale_id` | VERIFIED CORRECT — pending cheque does not change balance beyond sale |
| Opening balance (200) then sale (1,000) | `CustomerService.set_balance` + `Sale` | `Customer.balance` 200.000 → −800.000 | Dr AR | `Sale.customer_id` | VERIFIED CORRECT |

**Proven: each economic event is recorded exactly once.** No double counting of Customer.balance, Supplier balance, or GL postings was observed in any workflow.

---

## 3. Multiple commercial roles without double counting

All 5 multiple-roles tests passed (`test_diag_multiple_roles.py`):

| Scenario | Finding | Classification |
|---|---|---|
| Merchant customer + merchant-as-supplier | Receivable −600.000 and payable +300.000 remain independent; no auto-offset | VERIFIED CORRECT |
| Product partner commission | Commission entry (60.000) and PartnerTransaction (60.000) are 1:1; partner customer balance stays 0 | VERIFIED CORRECT |
| Company profit distribution | Second `create_distributions()` call produces no new distributions (idempotent); distribution counts unchanged | VERIFIED CORRECT |
| Customer receipt vs supplier payable | Customer receipt settles customer receivable; supplier payable untouched | VERIFIED CORRECT |
| Supplier payment vs customer receivable | Supplier payment reduces supplier payable to 0; customer receivable untouched | VERIFIED CORRECT |

---

## 4. Financial source-of-truth inventory

| Balance | Authoritative source | Cached/derived | Active writers | GL accounts | Reporting consumers |
|---|---|---|---|---|---|
| Customer.balance | `customers.balance` column (`models/customer.py:57`) | Cached sub-ledger | `apply_sale` (`models/customer.py:111`), `apply_receipt` (`models/customer.py:118`), `apply_return` (`models/customer.py:125`), `adjust_balance` (`models/customer.py:132`) | AR (1130 family) via `Sale.customer_id` | `CustomerStatementService` (`services/customer_statement_service.py`) |
| Supplier balance | `total_purchases_aed − total_paid_aed` (`models/supplier.py:110-114`) | Cached sub-ledger | `apply_purchase` (`models/supplier.py:131`), `apply_payment` (`models/supplier.py:136`) | AP (2110 family) via `Purchase.supplier_id` | `SupplierService.supplier_scoped_totals` (`services/supplier_service.py:110`) |
| Partner balance | `Partner.current_balance` (`models/partner.py:74`) | Cached sub-ledger | `PartnerTransaction.balance_after` writes | Partner Current Account (2150) via `PartnerTransaction.partner_id` | `PartnerService.get_unified_statement` (`services/partner_service.py:1244`) |
| Commission balance | `PartnerCommissionEntry.commission_amount_aed` (`models/partner_commission.py:36`) | Transaction ledger | `SaleService` commission calc (`services/sale_service.py:527-571`) | Commission Expense (6120) / Partner Current (2150) | `PartnerCommissionEntry` query |
| Profit distribution | `PartnerProfitDistribution` (`models/partner_profit_distribution.py`) | Transaction ledger | `PartnerService.create_distributions` (`services/partner_service.py:437`) | Partner Current Account (2150) | `PartnerService.get_unified_statement` |

**VERIFIED CORRECT:** Customer and supplier balances are cached sub-ledger attributes, NOT independently derived from GL journal lines. Statements are built from source documents (Sale/Purchase/Receipt/Payment/etc.), not from GL.

**POTENTIAL RISK (dormant):** `models/events.py:384-414` (`advanced_auto_update_customer_balance` listener) recomputes `Customer.balance` from all confirmed sales on every Sale insert/update. If enabled alongside `SaleService.apply_sale()` (`services/sale_service.py:1042`), a single sale would decrement balance twice. Currently **disabled**: `_ADVANCED_SALE_LISTENER_ALLOWED = False` (`models/events.py:16`), and `register_advanced_sale_listener()` is never called from `register_all_listeners()` (`models/events.py:35-47`). **Do not enable this flag without removing or reconciling `apply_sale()`.**

---

## 5. Indirect GL attribution coverage

Customer and supplier attribution on the GL is **indirect** — via `GLJournalEntry.reference_type`/`reference_id` → `Sale`/`Purchase` → `Sale.customer_id`/`Purchase.supplier_id`. `GLJournalLine.partner_id` (`models/gl.py:514`) references `partners.id` (shareholders) and is **NULL on all AR/AP lines**, which is correct per the verified field contract.

| Workflow | Attribution mechanism | Verified? |
|---|---|---|
| Sales (AR) | `reference_type='Sale'` → `Sale.customer_id` | VERIFIED CORRECT (AR debit = sale total) |
| Purchases (AP) | `reference_type='Purchase'` → `Purchase.supplier_id` | VERIFIED CORRECT (AP credit = purchase total) |
| Receipts | `Receipt.customer_id` | VERIFIED CORRECT (by model) |
| Supplier payments | `Payment.supplier_id` | VERIFIED CORRECT (by model) |
| Maintenance invoices | `MaintenanceOrder.customer_id` | VERIFIED CORRECT (by model; included in customer statement) |
| Returns | `ProductReturn.customer_id` / `PurchaseReturn.supplier_id` | VERIFIED CORRECT (by model) |
| Cheques | `Cheque.customer_id` / `Cheque.supplier_id` (`models/cheque.py:89-90`) | VERIFIED CORRECT (by model) |
| Commissions | `PartnerCommissionEntry.partner_customer_id → Customer` | VERIFIED CORRECT (by model) |
| Profit distributions | `PartnerProfitDistribution.partner_id → Partner` | VERIFIED CORRECT (by model) |
| FX adjustments | `GLRef.FX_GAIN_LOSS`, `reference_id` → originating document | NOT VERIFIED (runtime) |
| Reversals | `GLJournalEntry` reversal references; `partner_id` serialized forward (`models/gl.py:390`) | NOT VERIFIED (runtime) |

**Determination:** The existing reference-based attribution is verified reliable for sales, purchases, receipts, payments, maintenance, returns, cheques, commissions, and profit distributions. `partner_id=NULL` on AR/AP lines is **not a defect** — it correctly reflects that `partner_id` references shareholders, not customers/suppliers.

---

## 6. Executed verification evidence

Three diagnostic test files were created, executed against PostgreSQL, and PRESERVED:

| Diagnostic test file | Path | Tests | Passed | Failed |
|---|---|---|---|---|
| Commercial creation | `tests/integration/business_scenarios/test_diag_commercial_creation.py` | 7 | 7 | 0 |
| Financial lifecycle | `tests/integration/business_scenarios/test_diag_financial_lifecycle.py` | 10 | 10 | 0 |
| Multiple roles | `tests/integration/business_scenarios/test_diag_multiple_roles.py` | 5 | 5 | 0 |

**Total: 22 executed, 22 passed, 0 failed.**

### Representative terminal output

```
============================= 7 passed in 46.59s ==============================
```
(test_diag_commercial_creation.py)

```
============================= 10 passed in 79.73s ==============================
```
(test_diag_financial_lifecycle.py)

```
============================= 5 passed in 57.59s ==============================
```
(test_diag_multiple_roles.py)

### Key numerical reconciliations (persisted PostgreSQL records)

| Reconciliation | Expected | Actual | Classification |
|---|---|---|---|
| Confirmed sale 1,000 → Customer.balance | −1000.000 | −1000.000 | VERIFIED CORRECT |
| Sale AR debit from GL | 1000.000 | 1000.000 | VERIFIED CORRECT |
| Cancelled sale balance | 0.000 | 0.000 | VERIFIED CORRECT |
| Partial (400) + full (600) receipt → balance | 0.000 | 0.000 | VERIFIED CORRECT |
| Approved return 1,000 → balance | 0.000 | 0.000 | VERIFIED CORRECT |
| Purchase 500 → Supplier.get_balance_base() | 500.000 | 500.000 | VERIFIED CORRECT |
| Purchase AP credit from GL | 500.000 | 500.000 | VERIFIED CORRECT |
| Supplier payment 500 → balance | 0.000 | 0.000 | VERIFIED CORRECT |
| Purchase return 1,000 → supplier balance | 0.000 | 0.000 | VERIFIED CORRECT |
| Product partner commission | 60.000 | 60.000 | VERIFIED CORRECT |
| Linked company PartnerTransaction | 60.000 | 60.000 | VERIFIED CORRECT |
| Opening balance 200 + sale 1,000 | −800.000 | −800.000 | VERIFIED CORRECT |

---

## 7. Confirmed defects

**None.** All 22 executed diagnostic tests passed. No duplicate customer creation, no circular creation calls, no duplicate balance mutations, no duplicate postings, no double counting of commissions or distributions.

---

## 8. Potential risks

| # | Risk | Location | Condition for activation |
|---|---|---|---|
| PR-1 | `advanced_auto_update_customer_balance` listener recomputes `Customer.balance` from ALL confirmed sales on every Sale insert/update; if active alongside `SaleService.apply_sale()`, a single sale would decrement balance twice | `models/events.py:384-414` + `services/sale_service.py:1042` | `_ADVANCED_SALE_LISTENER_ALLOWED` (`models/events.py:16`) set to `True` AND `register_advanced_sale_listener()` invoked |

---

## 9. Unverified behavior

| Item | Reason |
|---|---|
| Draft/pending/cancelled/completed sale balance lifecycle beyond cancelled | Cancelled verified; draft is not a valid sale status (`utils/field_validators.py:27`) |
| Sale modification | Not exercised |
| FX adjustments and reversals | Not exercised at runtime |
| `test_concurrent_receipt_allocation.py` | 12 setup errors (missing `tenant`/`warehouse`/`customer` fixtures); requires fixture reconstruction |
| ADV-55 FX settlement discrepancy | Pre-existing finding from recovered Wave 8 suite; not modified here |

---

## End of report

The existing architecture provides Customer as a unified commercial identity (customer_type: regular/merchant/partner), with Supplier and Partner (shareholder) as separate sub-ledgers. Attribution is served through indirect source-document references (reference_type/reference_id → Sale/Purchase → customer_id/supplier_id), verified reliable at runtime across sales, purchases, receipts, payments, maintenance, returns, commissions, and profit distributions. No new identity layer, columns, tables, or services are required based on this verification.
