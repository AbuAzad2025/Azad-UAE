# Commercial Entity Accounting Architecture Discovery

**Date:** 2026-12-03
**Repository:** D:/recovers/data/karaj/azad-uae
**Branch:** main
**HEAD commit:** 0df0be7be6525c3ebcb28da81bfdbd64409c0d63
**Database:** postgresql+psycopg2://postgres@127.0.0.1:55434/azad_ops_audit (server port 55434)
**Database never accessed:** azad_full2026

**Restrictions honored:** Read-only discovery. No production code, test files, reports, migrations, or records modified. No new identity layer proposed. No `partner_id` semantics changed. No FX or concurrency fixes applied.

---

## 1. Actual Existing Entity Relationship Diagram

### Core commercial-party tables

```
┌─────────────────┐         ┌──────────────────┐         ┌─────────────────┐
│   customers     │         │    suppliers     │         │    partners     │
│  (Customer)     │         │   (Supplier)     │         │   (Partner)     │
├─────────────────┤         ├──────────────────┤         ├─────────────────┤
│ id (PK)         │         │ id (PK)          │         │ id (PK)         │
│ tenant_id (FK)  │─────────┤ tenant_id (FK)   │         │ tenant_id (FK)  │
│ name            │         │ name             │         │ name            │
│ customer_type   │         │ supplier_type    │         │ scope_type      │
│   "regular"     │         │   parts, etc.    │         │   company       │
│   "merchant"    │         │                  │         │   branch        │
│   "partner"     │         │                  │         │   warehouse     │
│ partner_id (FK) │─────────┤ (NO customer_id) │─────────┤ partner_type    │
│   → partners.id │         │                  │         │   investor, etc.│
│ balance         │         │                  │         │ current_balance │
│ total_purchases │         │ total_purchases_ │         │ total_profit_   │
│                 │         │   _aed           │         │   _received     │
│                 │         │ total_paid_aed   │         │ total_withdrawals│
└─────────────────┘         └──────────────────┘         └─────────────────┘
       │                                │                          │
       │                                │                          │
       ▼                                ▼                          ▼
  ┌──────────┐                    ┌──────────┐              ┌──────────┐
  │ sales    │                    │ purchases│              │PartnerTxn│
  │ receipts │                    │payments  │              │PartnerDist│
  │ returns  │                    │purchase_ │              │          │
  │ payments │                    │  returns │              │          │
  │ quotes   │                    │ maintenance│           │          │
  │ ...      │                    │  orders   │              │          │
  └──────────┘                    └──────────┘              └──────────┘
```

### Product-level partner / merchant links (both point INTO customers table)

```
┌─────────────────┐         ┌─────────────────────────┐
│    products     │         │   product_partners      │
│   (Product)     │         │  (ProductPartner)       │
├─────────────────┤         ├─────────────────────────┤
│ id (PK)         │         │ id (PK)                 │
│ partner_customer_ │───────┤ product_id (FK→products)│
│   id (FK→customers│         │ partner_customer_id   │
│   merchant_customer_│───────┤   (FK→customers.id)   │
│   id (FK→customers│         └─────────────────────────┘
│   id)
└─────────────────┘
```

### Commission entries (point INTO customers table)

```
┌─────────────────────────────┐
│ partner_commission_entries  │
├─────────────────────────────┤
│ partner_customer_id (FK→customers.id)
│ sale_id (FK→sales.id)
│ commission_amount_aed
└─────────────────────────────┘
```

---

## 2. Actual Automatic Customer Creation and Reuse Flows

### Finding: NO automatic customer creation from Supplier or Partner

**VERIFIED FROM SOURCE**

| Operation | Service / Route | Creates Customer? | Evidence |
|-----------|----------------|-------------------|----------|
| Create Supplier | `SupplierService.create_supplier` (`services/supplier_service.py:17-75`) | **NO** | Only creates a `Supplier` row. No `Customer` instantiation, no call to `CustomerService.create_customer`. |
| Create Partner | `routes/partners.py` partner create route + `Partner` model | **NO** | Only creates a `Partner` row. No `Customer` instantiation. |
| Create Customer | `CustomerService.create_customer` (`services/customer_service.py:18-58`) | **N/A** | Creates a standalone `Customer` row only. Does not create Supplier or Partner. |
| Link Customer↔Partner | `PartnerService.link_product_partner` (`services/partner_service.py:1197-1222`) | **NO** (manual link only) | Requires BOTH an existing `Partner` and an existing `Customer`. Sets `customer.partner_id = partner.id`. Explicitly requires `customer.customer_type in ("partner", "merchant")` (line 1214). |
| Store checkout | `StoreCheckoutService.get_or_create_customer` (`services/store_checkout_service.py:81-114`) | Creates standalone Customer | Creates Customer with `customer_type="regular"`. Not linked to any supplier/partner. |
| Shop customer auth | `ShopCustomerAuthService` (`services/shop_customer_auth_service.py:84-96`) | Creates standalone Customer | Creates Customer with `customer_type="regular"`. Not linked to any supplier/partner. |

**Conclusion: Creating a supplier, merchant, product-level partner, or company-level partner does NOT automatically create or reuse a Customer.** There is no automatic customer creation mechanism from any non-customer commercial entity.

### Customer reuse mechanisms

- `StoreCheckoutService.get_or_create_customer` reuses an existing Customer matched by `tenant_id + phone` (line 93).
- `ShopCustomerAuthService` reuses an existing Customer matched by `tenant_id + phone` (line 84).
- All other creation paths (`CustomerService.create_customer`, AI actions, POS route) create new Customer records unconditionally.

---

## 3. Relationship Ownership and Cardinality

| Relationship | Cardinality | Owner | FK Constraint | Tenant-scoped? |
|-------------|-------------|-------|--------------|----------------|
| Customer → Tenant | N:1 | Customer | `customers.tenant_id → tenants.id` | YES |
| Supplier → Tenant | N:1 | Supplier | `suppliers.tenant_id → tenants.id` | YES |
| Partner → Tenant | N:1 | Partner | `partners.tenant_id → tenants.id` | YES |
| Customer → Partner (dual-role) | N:1 (optional) | Customer | `customers.partner_id → partners.id` (SET NULL) | YES (enforced in service) |
| Product → ProductPartner (partner share) | 1:N | ProductPartner | `product_partners.product_id → products.id` | YES |
| ProductPartner → Customer (partner customer) | N:1 | ProductPartner | `product_partners.partner_customer_id → customers.id` | YES (via product) |
| Product → Customer (merchant customer) | N:1 (optional) | Product | `products.merchant_customer_id → customers.id` | YES |
| PartnerCommissionEntry → Customer | N:1 | CommissionEntry | `partner_commission_entries.partner_customer_id → customers.id` | YES |
| Sale → Customer | N:1 | Sale | `sales.customer_id → customers.id` | YES |
| Purchase → Supplier | N:1 | Purchase | `purchases.supplier_id → suppliers.id` | YES |
| Payment → Customer or Supplier | N:1 (either) | Payment | `payments.customer_id → customers.id` OR `payments.supplier_id → suppliers.id` | YES |
| Receipt → Customer | N:1 | Receipt | `receipts.customer_id → customers.id` | YES |
| MaintenanceOrder → Customer | N:1 (optional) | MaintenanceOrder | `maintenance_orders.customer_id → customers.id` (SET NULL) | YES |
| MaintenancePurchaseOrder → Supplier | N:1 (optional) | MaintenancePurchaseOrder | `maintenance_purchase_orders.supplier_id → suppliers.id` (SET NULL) | YES |
| PartnerTransaction → Partner | N:1 | PartnerTransaction | `partner_transactions.partner_id → partners.id` | YES |
| PartnerProfitDistribution → Partner | N:1 | Distribution | `partner_profit_distributions.partner_id → partners.id` | YES |

---

## 4. Financial Roles of Customers, Suppliers, Merchants, and Both Partner Types

### Customer (unified commercial identity table)

**VERIFIED FROM SOURCE**

The `customers` table is the central commercial identity. `customer_type` (`models/customer.py:26`) supports three values:

| customer_type | Meaning | Used for |
|--------------|---------|----------|
| `regular` | Regular customer | Sales, receipts, payments, statements |
| `merchant` | Merchant/dealer | Product merchant pricing (`models/product.py:125`, `services/pricing_service.py:26`), commissions |
| `partner` | Product-level partner | Product partner shares (`models/product.py:57`), commissions (`services/sale_service.py:527-571`) |

**Customer balance** (`models/customer.py:57`): Cached column `balance`. Sign convention: positive = customer has credit with us, negative = customer owes us. Updated via:
- `apply_sale(amount)` — debits customer (sale increases what they owe) (`models/customer.py:111-116`)
- `apply_receipt(amount)` — credits customer (payment received) (`models/customer.py:118-123`)
- `apply_return(amount)` — credits customer (return) (`models/customer.py:125-130`)
- `adjust_balance(delta)` — manual adjustment (`models/customer.py:132-137`)
- Auto-update listener (`models/events.py:384-414`): `after_insert`/`after_update` on Sale recomputes balance from all confirmed sales.

**Customer is used as the transactional account for:**
- Sales (AR), receipts, payments (incoming), product returns, quotations, maintenance orders/invoices/receipts/returns, cheques, CRM leads, helpdesk tickets, projects, card vault, email marketing, shop customer accounts.

### Supplier (separate table, NO link to Customer)

**VERIFIED FROM SOURCE**

`models/supplier.py:13-226`. Completely separate table from `customers`. No `customer_id` field, no relationship to Customer.

**Supplier balance** (`models/supplier.py:110-114`): `get_balance_base()` = `total_purchases_aed - total_paid_aed`. Cached columns:
- `total_purchases_aed` — updated via `apply_purchase()` (`models/supplier.py:131-134`)
- `total_paid_aed` — updated via `apply_payment()` (`models/supplier.py:136-139`)

**Supplier is used as the transactional account for:**
- Purchases (AP), purchase returns, outgoing payments, maintenance spare-part purchase orders, cheques (outgoing).

### Merchant

**VERIFIED FROM SOURCE**

A "merchant" is NOT a separate table. It is a `Customer` with `customer_type="merchant"` (`models/customer.py:154`). Used for:
- Product merchant pricing: `Product.merchant_customer_id → customers.id` (`models/product.py:125`)
- Pricing lookup: `services/pricing_service.py:24-26` — `customer_type == "merchant"` uses `product.merchant_price`
- AI service: `services/ai_service.py:483` — `customer.customer_type == "merchant"` affects pricing
- Reports: `services/reports_query_service.py:863` — filters `customer_type="merchant"`

### Product-level partner

**VERIFIED FROM SOURCE**

A "product-level partner" is NOT a separate table. It is a `Customer` with `customer_type="partner"` (`models/customer.py:155`). Used for:
- Product partner shares: `Product.partner_customer_id → customers.id` (`models/product.py:57`), `ProductPartner.partner_customer_id → customers.id` (`models/product_partners.py:57`)
- Commission entries: `PartnerCommissionEntry.partner_customer_id → customers.id` (`models/partner_commission.py:23`)
- Sale commission calculation: `services/sale_service.py:527-571` — iterates `product.partner_shares`, looks up `Customer` with `customer_type="partner"`

### Company-level partner (shareholder)

**VERIFIED FROM SOURCE**

`models/partner.py:22-149`. Separate table `partners` (shareholders/partners module). NOT a Customer.

Scope types: `company`, `branch`, `warehouse`. Partner types: `investor`, `working_partner`, `silent_partner`, `branch_partner`, `warehouse_partner`.

**Partner balance** (`models/partner.py:74-80`): Cached columns `current_balance`, `total_profit_received`, `total_loss_borne`, `total_withdrawals`, `total_additional_investment`. Updated via `PartnerTransaction` records.

**Partner is used as the transactional account for:**
- Profit distributions (`PartnerProfitDistribution`), partner transactions (`PartnerTransaction`), partner current account GL postings (`services/commission_gl_service.py`).

### Dual-role link (Customer ↔ Partner)

**VERIFIED FROM SOURCE**

`Customer.partner_id` (`models/customer.py:42-47`) is an optional FK to `partners.id`. Set manually via `PartnerService.link_product_partner()` (`services/partner_service.py:1197-1222`):

```python
def link_product_partner(partner_id, customer_id, tenant_id=None):
    partner = db.session.get(Partner, partner_id)
    customer = db.session.get(Customer, customer_id)
    # ... tenant checks ...
    if customer.customer_type not in ("partner", "merchant"):  # line 1214
        return False
    customer.partner_id = partner.id  # line 1216
```

**This is MANUAL, not automatic.** Requires an existing Customer (of type partner/merchant) and an existing Partner, same tenant.

---

## 5. Actual Balance Storage and Calculation Mechanisms

| Entity | Balance Storage | Calculation | Source of Truth | Reconciled to GL? |
|--------|----------------|-------------|-----------------|-------------------|
| Customer | `Customer.balance` column (cached) | Cached, updated by `apply_*` methods + events.py auto-update listener | `models/customer.py:57` | **NO** — balance is a cached sub-ledger attribute, not derived from GL journal lines |
| Supplier | `total_purchases_aed` − `total_paid_aed` (cached) | Cached columns, updated by `apply_purchase`/`apply_payment` | `models/supplier.py:110-114` | **NO** — cached sub-ledger attribute |
| Partner | `current_balance` (cached) | Cached column, updated via `PartnerTransaction.balance_after` | `models/partner.py:74` | **NO** — separate partner sub-ledger |

**Independent GL balance calculation:** None of the three balances is independently calculated from GL journal lines. `CustomerStatementService` builds statements from source documents (Sale, Receipt, Payment, ProductReturn, Maintenance*) rather than from GL lines. `SupplierService.supplier_scoped_totals` similarly builds from Purchase/Payment/MaintenancePurchaseOrder.

**VERIFIED FROM SOURCE:** `Customer.get_balance_aed()` returns `self.balance` (cached column). `Supplier.get_balance_base()` returns `total_purchases_aed - total_paid_aed` (cached columns). Neither queries `GLJournalLine`.

---

## 6. Existing GL Attribution and Account Mappings

### GLJournalLine.partner_id

**VERIFIED FROM SOURCE** (`models/gl.py:514`)

```python
partner_id = db.Column(db.Integer, db.ForeignKey("partners.id", ondelete="RESTRICT"), nullable=True, index=True)
```

- References `partners.id` (shareholders table), NOT `customers` or `suppliers`
- Nullable, indexed
- Serialized in reversal entries (`models/gl.py:390`)
- Queried by `GLService.get_partner_ledger(partner_id)` (`services/gl_service.py:1312`): `GLJournalLine.partner_id == partner_id`

### AR/AP posting — partner_id NOT set

**VERIFIED FROM SOURCE**

- `SaleService.create_sale` (`services/sale_service.py:890-896`): AR debit line built with NO `partner_id` → defaults to NULL
- `PurchaseService.create_purchase` (`services/purchase_service.py:438-443`): AP credit line built with NO `partner_id` → defaults to NULL

### Indirect customer/supplier attribution

Customer and supplier attribution on the GL is indirect, via:
- `GLJournalEntry.reference_type` + `reference_id` → `Sale`/`Purchase` → `Sale.customer_id` / `Purchase.supplier_id`
- `Receipt.customer_id`, `Payment.customer_id`, `Payment.supplier_id`

### Commission GL posting

`services/commission_gl_service.py` posts partner commissions:
- Dr `COMMISSION_EXPENSE`, Cr `PARTNER_CURRENT_ACCOUNT` (concept-based account resolution)
- `reference_type = GLRef.PARTNER_COMMISSION`, `reference_id = sale.id`
- No `partner_id` set on GL lines (uses concept-based account resolution)
- Separately syncs `PartnerTransaction` ledger via `_sync_partner_ledger_for_commissions()` which uses `Customer.partner_id` to find the company-level Partner

---

## 7. Sources of Financial Truth

| Domain | Authoritative Source | Model/File |
|--------|---------------------|------------|
| Customer sub-ledger balance | `Customer.balance` (cached column) | `models/customer.py:57` |
| Supplier sub-ledger balance | `total_purchases_aed - total_paid_aed` (cached columns) | `models/supplier.py:110-114` |
| Partner sub-ledger balance | `Partner.current_balance` (cached column) | `models/partner.py:74` |
| GL journal entries | `GLJournalEntry` + `GLJournalLine` | `models/gl.py:214,451` |
| Customer statement | Source documents (Sale, Receipt, Payment, ProductReturn, Maintenance*) | `services/customer_statement_service.py` |
| Supplier statement | Source documents (Purchase, Payment, PurchaseReturn, MaintenancePurchaseOrder) | `services/supplier_service.py` |
| Partner statement | `PartnerTransaction` + `PartnerProfitDistribution` | `services/partner_service.py` |
| GL account resolution | `GLService.resolve_gl_account` (concept → account via tenant mapping) | `services/gl_service.py` |

**CONFIRMED:** Customer and supplier balances are NOT independently reconciled to GL. They are cached sub-ledger attributes updated by application logic. The events.py listener (`models/events.py:384-414`) auto-updates `Customer.balance` from confirmed sales on every Sale insert/update.

---

## 8. Confirmed Duplicate Identity or Circular Dependency Defects

### No automatic customer creation — CONFIRMED ABSENCE

**VERIFIED FROM SOURCE:** `SupplierService.create_supplier` does not create a Customer. `Partner` creation does not create a Customer. `link_product_partner` is manual and requires both records to already exist.

**CONCLUSION:** No duplicate customer creation from supplier/partner. No circular creation calls. No recursive event handlers around customer↔supplier↔partner creation.

### Separate tables = separate balances (by design, not a defect)

Supplier and Customer are separate tables with NO link. A supplier who is also a customer has TWO separate records with TWO separate balances. This is **by design** — they represent distinct financial obligations (AP vs AR). This is NOT a defect; it is the existing architecture.

### reports_query_service.py:164 alias — NOT a defect

**VERIFIED FROM SOURCE** (`services/reports_query_service.py:154-165`):

```python
Customer.id.label("partner_id"),
```

This is a LOCAL query alias in a partner commission report. It joins `PartnerCommissionEntry.partner_customer_id → Customer.id` and labels `Customer.id` as `partner_id` for the report output. It does NOT reference `GLJournalLine.partner_id` (which references `partners.id`). It does not produce identity collisions because it is scoped to the commission report query and never written to the GL. **NOT a confirmed defect.**

### events.py auto-update listener — potential for double counting with apply_sale

**POTENTIAL RISK** (not confirmed defect): `models/events.py:384-414` has an `after_insert`/`after_update` listener on Sale that recomputes `Customer.balance` from all confirmed sales. Meanwhile, `SaleService.fulfill_sale` (`services/sale_service.py:1042`) calls `customer.apply_sale(amount_aed)`. Both paths update `Customer.balance`. If both run in the same transaction, the listener's recompute could overwrite the `apply_sale` increment, or vice versa. This needs runtime verification but is a potential double-update risk.

---

## 9. Confirmed Duplicate Posting or Balance Defects

**No confirmed duplicate posting or balance defects found during this read-only discovery.**

The following were checked and found NOT to be defects:
- No automatic customer creation from supplier/partner (by design)
- `reports_query_service.py:164` alias is a local report alias, not a GL collision
- `Customer.partner_id` is a manual dual-role link, not automatic

The following is a potential risk requiring runtime verification:
- events.py customer balance auto-update vs SaleService.apply_sale — both update `Customer.balance`; potential for overwrite in same transaction.

---

## 10. Existing Mechanisms That Already Satisfy the Accounting Requirements

### Customer as unified commercial identity — ALREADY EXISTS

**VERIFIED FROM SOURCE**

The `customers` table already functions as a central commercial identity with `customer_type` supporting "regular", "merchant", and "partner". Merchants and product-level partners ARE customer records. The architecture already allows one commercial entity to have multiple roles:

- A Customer of type "partner" can be linked to a company-level Partner via `Customer.partner_id` (manual `link_product_partner`)
- A product can have both a `partner_customer_id` and a `merchant_customer_id` (both FK to customers)
- `PartnerCommissionEntry.partner_customer_id` points to a Customer

### Indirect attribution via source documents — ALREADY EXISTS

AR and AP attribution is recovered through `reference_type`/`reference_id` → `Sale`/`Purchase` → `customer_id`/`supplier_id`. Customer statements (`CustomerStatementService`) and supplier statements (`SupplierService.supplier_scoped_totals`) are built from source documents, not GL lines.

### Maintenance module uses Customer as single balance — ALREADY EXISTS

**VERIFIED FROM SOURCE** (`services/customer_statement_service.py:79-110`): The customer statement service explicitly includes maintenance invoices, receipts, and returns alongside sales, receipts, and returns. Comment at line 79-82: "The maintenance module has its own receivable, but the customer has one balance: what they owe the company."

---

## 11. Unverified Behavior and Uncertainties

| Item | Status | Details |
|------|--------|---------|
| events.py auto-update vs apply_sale double-update | POTENTIAL RISK | Both update `Customer.balance`; not verified at runtime |
| Supplier as customer duplication | NOT A DEFECT (by design) | Separate tables, separate balances — intentional |
| Historical data with NULL customer_id/supplier_id on GL lines | NOT VERIFIED | All existing AR/AP lines have partner_id=NULL; no customer_id/supplier_id columns exist on GLJournalLine |
| Multi-role customer (one Customer with multiple partner links) | NOT VERIFIED | `link_product_partner` enforces one partner per customer (`customer.partner_id` is a single FK), but not verified at runtime |
| Cross-tenant relationship risks | NOT VERIFIED | All FKs and service checks enforce tenant_id, but not tested at runtime in this discovery |

---

## 12. Exact Source File Paths and Line Numbers

### Customer model
- `models/customer.py:7` — class definition, `__tablename__ = "customers"`
- `models/customer.py:16-22` — id, tenant_id FK
- `models/customer.py:26` — customer_type column (default "regular")
- `models/customer.py:42-47` — partner_id FK to partners.id (optional dual-role link)
- `models/customer.py:57` — balance column
- `models/customer.py:74-78` — relationships: sales, receipts, tenant, fiscal_position, partner_profile
- `models/customer.py:111-116` — apply_sale()
- `models/customer.py:118-123` — apply_receipt()
- `models/customer.py:125-130` — apply_return()
- `models/customer.py:132-137` — adjust_balance()
- `models/customer.py:151-157` — get_type_display() (types: regular, merchant, partner)

### Supplier model
- `models/supplier.py:13` — class definition, `__tablename__ = "suppliers"`
- `models/supplier.py:16-22` — id, tenant_id FK
- `models/supplier.py:100-101` — relationships: purchases, tenant
- `models/supplier.py:110-114` — get_balance_base() = total_purchases_aed - total_paid_aed
- `models/supplier.py:131-134` — apply_purchase()
- `models/supplier.py:136-139` — apply_payment()

### Partner model
- `models/partner.py:22` — class definition, `__tablename__ = "partners"`
- `models/partner.py:26-32` — id, tenant_id FK
- `models/partner.py:38-42` — scope_type (company/branch/warehouse), scope_id
- `models/partner.py:44-46` — partner_type
- `models/partner.py:74-80` — balance columns (current_balance, total_profit_received, etc.)

### Product model (partner/merchant customer links)
- `models/product.py:40-70` — ProductPartner table, partner_customer_id FK→customers.id
- `models/product.py:125-126` — merchant_customer_id FK→customers.id

### Partner commission
- `models/partner_commission.py:23` — partner_customer_id FK→customers.id
- `models/partner_transaction.py:31` — partner_id FK→partners.id

### GL
- `models/gl.py:214` — GLJournalEntry class
- `models/gl.py:451-526` — GLJournalLine class, partner_id at line 514
- `models/gl.py:390` — partner_id serialized in reversal entries

### Services
- `services/customer_service.py:18-58` — create_customer() (no supplier/partner creation)
- `services/supplier_service.py:17-75` — create_supplier() (no customer creation)
- `services/partner_service.py:1197-1222` — link_product_partner() (manual link, requires existing Customer+Partner)
- `services/commission_gl_service.py:19-82` — _sync_partner_ledger_for_commissions() (uses Customer.partner_id)
- `services/commission_gl_service.py:85-140` — post_sale_commissions() (GL posting, no partner_id on lines)
- `services/customer_statement_service.py:79-110` — includes maintenance in customer statement
- `services/store_checkout_service.py:81-114` — get_or_create_customer() (customer_type="regular")
- `services/shop_customer_auth_service.py:84-96` — customer creation (customer_type="regular")
- `services/sale_service.py:527-571` — commission calculation (partner_customer_id → Customer with type "partner")
- `services/sale_service.py:890-896` — AR posting (no partner_id)
- `services/purchase_service.py:438-443` — AP posting (no partner_id)

### Routes
- `routes/partners.py:686-708` — link_customer route (manual PartnerService.link_product_partner)
- `routes/partners.py:711-731` — unlink_customer route

### Events
- `models/events.py:384-414` — auto-update Customer.balance on Sale insert/update

### Reports
- `services/reports_query_service.py:154-165` — Customer.id.label("partner_id") local report alias

---

## Summary Classification

| Finding | Classification |
|---------|---------------|
| Customer is a unified commercial identity (customer_type: regular/merchant/partner) | VERIFIED FROM SOURCE |
| Supplier is a separate table with NO link to Customer | VERIFIED FROM SOURCE |
| Partner (shareholder) is a separate table with NO automatic link to Customer | VERIFIED FROM SOURCE |
| Creating a supplier does NOT automatically create a Customer | VERIFIED FROM SOURCE |
| Creating a partner does NOT automatically create a Customer | VERIFIED FROM SOURCE |
| link_product_partner is manual, not automatic | VERIFIED FROM SOURCE |
| GLJournalLine.partner_id references partners.id, NOT customers/suppliers | VERIFIED FROM SOURCE |
| AR/AP journal lines do NOT set partner_id (defaults to NULL) | VERIFIED FROM SOURCE |
| Customer/supplier balances are cached, NOT reconciled to GL | VERIFIED FROM SOURCE |
| reports_query_service.py:164 alias is a local report alias, not a GL collision | VERIFIED FROM SOURCE |
| No automatic customer creation → no circular creation calls | VERIFIED FROM SOURCE |
| Customer ↔ Partner dual-role link is manual | VERIFIED FROM SOURCE |
| Customer maintenance integration (one balance across sales + maintenance) | VERIFIED FROM SOURCE |
| events.py auto-update vs apply_sale potential double-update | POTENTIAL RISK |

**No new columns, tables, or services were proposed or created. The existing architecture already provides customer as a unified commercial identity with merchant/partner subtypes, and supplier/partner as separate sub-ledgers. The attribution requirement is served through indirect source-document references (reference_type/reference_id → Sale/Purchase → customer_id/supplier_id), not through direct party columns on GL journal lines.**
