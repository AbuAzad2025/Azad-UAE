# GL Partner Attribution Integrity Report

## Phase 10: GL Partner Attribution Integrity

**Status**: STARTED  
**Historical Integrity**: PARTIAL PASS  
**Concurrency Integrity**: VERIFIED  
**Overall Status**: PARTIAL PASS  

### Step 0 — Close minor evidence discrepancies
- Reconcile reported 46 combined regression tests against actual pytest collection records
- Confirm whether receipt_unallocated_base() production code was modified or only test fixtures
- Confirm all 12 concurrency scenarios with actual transaction overlap and persisted financial reconciliation
- Execute repeated concurrency executions in three consecutive complete runs and alternate test order
- Preserve existing historical limitations without restarting historical investigations

### Step 1 — Audit authoritative partner attribution semantics
- **GLJournalLine.partner_id**: Inspect actual definition and usage
  - What entity partner_id references: Need to determine from model inspection
  - Whether it supports customers, suppliers or a shared partner model: Need to determine
  - Whether partner type is explicitly represented: Need to determine
  - Whether customer and supplier identifiers can overlap: Need to determine
  - How tenant ownership is enforced: Need to determine
  - Which account types require partner attribution: Need to determine
  - Which account types permit optional attribution: Need to determine
  - How historical journals without attribution are interpreted: Need to determine

- **Inspect model definitions**:
  - GLJournalLine model: Need to inspect for partner_id field
  - Partner model (models/partner.py): Supports 3 partnership scopes (company, branch, warehouse), 5 partner types (investor, working_partner, silent_partner, branch_partner, warehouse_partner)
  - GLAccount model: type (asset, liability, equity, revenue, expense), sub_type (receivable, payable, cash, bank, inventory, fixed_asset, etc.)
  - No obvious partner_id in GLJournalLine from code review

- **Inspect relevant code**:
  - Model definitions, foreign keys, relationships
  - Validation rules
  - Services (sale_service, payment_service, receipt_service, etc.)
  - Reporting queries
  - Existing tests

- **Create attribution contract** based on existing architecture and accounting requirements

### Step 2 — Inventory all AR/AP posting paths
Include paths:
- Sales invoices, Purchase invoices, Customer receipts, Supplier payments
- Partial settlements, Overpayments and advance credits
- Sales returns, Purchase returns, Customer refunds, Supplier refunds
- Credit and debit notes, Opening balances, Manual journals
- Cheque clearance and rejection, Realized FX adjustments
- Unrealized FX revaluation, Receipt and payment allocation
- Reversals and cancellations, Write-offs and authorized adjustments

For each path document:
- Source service and method
- Reference type
- Affected AR/AP account
- Authoritative customer or supplier identity
- Current partner attribution
- Tenant validation
- Reversal attribution behavior
- Relevant reporting consumers
- Existing verification evidence

Classify as VERIFIED, DEFECT CONFIRMED, NOT VERIFIED, or NOT APPLICABLE.

### Step 3 — Reproduce confirmed defects
- Use isolated integration scenarios to determine whether missing or incorrect attribution causes:
  - Incorrect customer-specific GL balances
  - Incorrect supplier-specific GL balances
  - Unattributed AR/AP control-account movements
  - Incorrect statement reconciliation
  - Incorrect aging reports
  - Incorrect opening balances
  - Partner identity collisions
  - Cross-tenant financial attribution
  - Reversal attribution loss
- Provide actual persisted journal lines and numerical discrepancies
- Do not modify production code based only on assumptions or static inspection

### Step 4 — Mandatory Partner Attribution Tests
Create tests/integration/business_scenarios/test_gl_partner_attribution.py with:

- PA-01: Customer invoice attribution
- PA-02: Supplier invoice attribution
- PA-03: Customer receipt allocation
- PA-04: Supplier payment allocation
- PA-05: FX gain and loss (AED tenant, USD invoice at 3.60, receipts at 3.67 and 3.70)
- PA-06: Returns, refunds and credit adjustments
- PA-07: Opening balances
- PA-08: Reversal and cancellation
- PA-09: Partner identity collisions
- PA-10: Multi-tenant isolation
- PA-11: Manual journals
- PA-12: Cheque lifecycle
- PA-13: FX revaluation
- PA-15: Full subledger reconciliation

### Step 5 — Evidence-based correction
- Fix only demonstrated attribution defects
- Use verified authoritative partner model and existing tenant architecture
- Centralize attribution handling where consistent with current design
- Ensure every required AR/AP journal line carries valid attribution
- Partner ownership matches the transaction tenant
- Reversals preserve original attribution
- Duplicate settlement and reversal protections remain intact
- Transaction atomicity is preserved
- Existing currency and settlement semantics remain unchanged

Do not:
- Blindly assign Customer.id or Supplier.id to partner_id
- Introduce silent partner fallbacks
- Use arbitrary placeholder partners
- Infer ambiguous historical identities
- Force unrelated accounts to carry partner references
- Introduce compensating balance adjustments
- Change existing financial field meanings
- Modify historical production journals
- Perform unauthorized migrations or schema changes

### Step 6 — Mandatory financial reconciliation
For every applicable scenario, verify persisted records using a fresh database session. Assert:
- Valid partner identity
- Correct partner type, where applicable
- Correct tenant ownership
- Correct GL account
- Correct debit and credit amounts
- Correct historical settlement
- Correct customer or supplier balance
- Correct invoice outstanding balance
- Correct unallocated credits
- Correct partner-specific GL balance
- Correct control-account balance
- No orphan or duplicate financial records
- Balanced journal entries

Where legacy unattributed movements exist, report them separately. Do not claim that the sum of attributed balances must equal the complete GL balance while silently excluding legitimate unattributed or historical movements. Any difference must be explained and reconciled.

### Step 7 — Regression execution
Run:
1. test_gl_partner_attribution.py
2. test_wave8_fx.py
3. test_historical_reporting.py
4. test_concurrent_receipt_allocation.py
5. Both P0 receipt tests
6. Relevant sales, purchase, customer and supplier suites
7. Receipt, payment, cheque, FX and reversal suites
8. Financial reporting and aging suites
9. Tenant-isolation and accounting integrity suites

Preserve previously verified concurrency, settlement, FX and reversal behavior.

Run:
- ruff check .
- ruff format . --check
- check_service_side_effects.py
- check_txn_boundaries.py

Provide exact test commands, collected counts, passed, failed, skipped and xfailed totals.

Do not report unexecuted scenarios as PASS. Do not weaken existing assertions or hide failures through test exclusions.

### Step 7 — Safety restrictions
- Work exclusively in ERP FULL
- Use only the isolated azad_ops_audit database on 127.0.0.1:55434
- Verify the effective database connection before executing tests
- Never access, modify, reset or test azad_full2026
- Preserve production database guards
- Do not modify historical production records
- Do not perform historical partner backfills
- Do not perform unauthorized migrations or schema changes
- Do not change is_reversed semantics
- Do not introduce silent exchange-rate fallbacks
- Do not redesign unrelated services
- Do not commit or deploy

### Step 8 — Required deliverables
Create GL_PARTNER_ATTRIBUTION_INTEGRITY_REPORT.md including:
1. Authoritative partner_id semantic contract
2. Complete AR/AP posting-path inventory
3. PA-01 through PA-15 verification matrix
4. Confirmed attribution defects
5. Exact source and test changes with line numbers
6. Before/after persisted journal evidence
7. Customer-specific GL reconciliation
8. Supplier-specific GL reconciliation
9. AR/AP control-account reconciliation
10. Historical unattributed journal limitations
11. Cross-tenant isolation evidence
12. Complete regression results
13. Static integrity results
14. Production database protection evidence
15. Remaining confirmed defects and unverified requirements

Provide separate final verdicts for:
- Historical Financial Integrity
- Concurrent Receipt Allocation Integrity
- GL Partner Attribution Integrity
- Overall ERP Financial Integrity

Use PASS, PARTIAL PASS, FAIL or NOT EXECUTED.

Do not declare overall financial integrity PASS merely because the new attribution tests pass.

### Final execution directive
Audit, reproduce, implement where necessary, execute and verify. Do not restart completed historical phases. Do not return another historical completion summary. Stop for human review after completing Phase 10.

---
*Phase 10: GL Partner Attribution Integrity - Audit and verification phase.*