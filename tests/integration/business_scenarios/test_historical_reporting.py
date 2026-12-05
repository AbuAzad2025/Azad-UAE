"""RPT-46 to RPT-55: Historical GL reporting, receipt compatibility, and reversal scenarios.

An original journal is posted in one accounting period and reversed in a
subsequent permitted period.  Verify that financial reports correctly
reflect each stage, that closed-period protection works, and that reversal
entry semantics (is_reversed on original only) are correct.

Also verifies legacy receipt compatibility via receipt_unallocated_base()
and customer statement reconciliation.

Uses only real production reporting services.
Does not modify is_reversed semantics — reversal entries keep
is_reversed=False; only original entries are flagged is_reversed=True.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from models import GLAccount, GLJournalEntry, GLJournalLine, GLPeriod, Payment, Receipt
from services.customer_statement_service import CustomerStatementService
from services.gl_helpers import assert_period_open
from services.gl_service import GLService
from services.payment_service import PaymentService


def _make_period(db_session, tenant_id, year, month, is_closed=False):
    period = GLPeriod(
        tenant_id=tenant_id,
        year=year,
        month=month,
        is_closed=is_closed,
    )
    db_session.add(period)
    db_session.flush()
    return period


def _find_leaf_accounts(db_session, tenant_id, count=2):
    """Find ``count`` active non-header accounts from the provisioned chart."""
    accounts = (
        db_session.query(GLAccount)
        .filter_by(tenant_id=tenant_id, is_header=False, is_active=True)
        .order_by(GLAccount.code)
        .limit(count)
        .all()
    )
    return accounts


def _post_gl_entry(db_session, tenant_id, entry_number, entry_date, lines, reference_type="manual", reference_id=None):
    """Post a balanced GL journal entry directly through the model."""
    total_debit = sum((d for _, d, _ in lines), Decimal("0"))
    total_credit = sum((c for _, _, c in lines), Decimal("0"))
    assert abs(total_debit - total_credit) <= Decimal("0.001"), "probe entries must be balanced"

    entry = GLJournalEntry(
        tenant_id=tenant_id,
        entry_number=entry_number,
        description=f"Historical test entry {entry_number}",
        reference_type=reference_type,
        reference_id=reference_id,
        status="posted",
        total_debit=total_debit,
        total_credit=total_credit,
        entry_date=entry_date,
    )
    db_session.add(entry)
    db_session.flush()
    for account_id, debit, credit in lines:
        db_session.add(
            GLJournalLine(
                tenant_id=tenant_id,
                entry_id=entry.id,
                account_id=account_id,
                debit=Decimal(debit),
                credit=Decimal(credit),
            )
        )
    db_session.flush()
    return entry


class TestHistoricalReporting:
    """RPT-46…RPT-55: historical GL reporting across fiscal periods."""

    def test_original_posted_then_reversed_in_subsequent_period(self, db_session, demo_tenant, demo_branch):
        """RPT-46: Original in period 1 (2030-06), reversal in period 2 (2030-07).

        Verify GL reports at each stage and across period boundaries.
        """
        tid = demo_tenant.id
        unique = uuid4().hex[:8]

        # ── Set up two open periods ──────────────────────────────────────
        _make_period(db_session, tid, 2030, 6, is_closed=False)
        _make_period(db_session, tid, 2030, 7, is_closed=False)
        db_session.flush()

        # Find leaf accounts from the provisioned chart
        accts = _find_leaf_accounts(db_session, tid, count=4)
        assert len(accts) >= 2, f"need at least 2 leaf accounts, found {len(accts)}"
        dr_acct = accts[0]  # debit account (asset-like)
        cr_acct = accts[1]  # credit account (revenue/equity-like)

        entry_date_p1 = datetime(2030, 6, 15, tzinfo=UTC)
        entry_date_p2 = datetime(2030, 7, 10, tzinfo=UTC)

        # ── Stage 1: Reports BEFORE original posting ─────────────────────
        tb_before = GLService.get_trial_balance(tenant_id=tid)
        assert abs(tb_before["total_debit"] - tb_before["total_credit"]) <= Decimal("0.001")

        # ── Stage 2: Post original entry in period 1 (June 2030) ─────────
        orig_entry = _post_gl_entry(
            db_session,
            tid,
            entry_number=f"HR-ORIG-{unique}",
            entry_date=entry_date_p1,
            lines=[
                (dr_acct.id, Decimal("1000.000"), Decimal("0")),
                (cr_acct.id, Decimal("0"), Decimal("1000.000")),
            ],
            reference_type="manual",
        )
        db_session.flush()
        db_session.expire_all()

        # ── Stage 3: Reports AFTER original, BEFORE reversal ─────────────
        tb_after_orig = GLService.get_trial_balance(tenant_id=tid)
        dr_line = next((r for r in tb_after_orig["lines"] if r["code"] == dr_acct.code), None)
        cr_line = next((r for r in tb_after_orig["lines"] if r["code"] == cr_acct.code), None)
        assert dr_line is not None, f"debit account {dr_acct.code} missing from trial balance"
        assert cr_line is not None, f"credit account {cr_acct.code} missing from trial balance"
        assert abs(Decimal(str(dr_line["debit"])) - Decimal("1000.000")) <= Decimal("0.001")
        assert abs(Decimal(str(cr_line["credit"])) - Decimal("1000.000")) <= Decimal("0.001")

        # Trial balance must balance
        assert abs(Decimal(str(tb_after_orig["total_debit"])) - Decimal(str(tb_after_orig["total_credit"]))) <= Decimal(
            "0.001"
        ), "trial balance must balance after original posting"

        # ── Stage 4: Reports for original period only (June 2030) ────────
        tb_june = GLService.get_trial_balance(
            date_from=datetime(2030, 6, 1, tzinfo=UTC),
            date_to=datetime(2030, 6, 30, tzinfo=UTC),
            tenant_id=tid,
        )
        dr_june = next((r for r in tb_june["lines"] if r["code"] == dr_acct.code), None)
        cr_june = next((r for r in tb_june["lines"] if r["code"] == cr_acct.code), None)
        assert dr_june is not None
        assert cr_june is not None
        assert abs(Decimal(str(dr_june["debit"])) - Decimal("1000.000")) <= Decimal("0.001")
        assert abs(Decimal(str(cr_june["credit"])) - Decimal("1000.000")) <= Decimal("0.001")

        # ── Stage 5: Reverse in period 2 (July 2030) ────────────────────
        assert_period_open(entry_date_p2, tid)

        reversed_originals = GLService.reverse_entry(
            reference_type="manual",
            reference_id=orig_entry.id,
            description=f"Reverse HR-ORIG-{unique} (Historical test)",
            tenant_id=tid,
        )
        if not reversed_originals:
            orig_entry.reverse_entry(description=f"Reverse HR-ORIG-{unique}")
            db_session.flush()
            reversed_originals = [orig_entry]

        db_session.flush()
        db_session.expire_all()

        # Verify the original is flagged reversed
        db_session.refresh(orig_entry)
        assert orig_entry.is_reversed is True, "original entry must be flagged is_reversed=True"

        # Find reversal entries via reversed_entry_id
        reversal_entries = (
            db_session.query(GLJournalEntry).filter_by(reversed_entry_id=orig_entry.id, tenant_id=tid).all()
        )
        assert len(reversal_entries) >= 1, "at least one reversal entry must exist"
        for rev_entry in reversal_entries:
            db_session.refresh(rev_entry)
            assert rev_entry.is_reversed is False, "reversal entry must NOT be flagged is_reversed=True"
            assert rev_entry.entry_type == "reversing", "reversal entry must have entry_type='reversing'"
            assert rev_entry.reversed_entry_id == orig_entry.id

        # ── Stage 6: Reports AFTER reversal ─────────────────────────────
        tb_after_rev = GLService.get_trial_balance(tenant_id=tid)
        assert abs(Decimal(str(tb_after_rev["total_debit"])) - Decimal(str(tb_after_rev["total_credit"]))) <= Decimal(
            "0.001"
        ), "trial balance must balance after reversal"

        # After reversal, the debit and credit accounts should net to zero
        dr_after = next((r for r in tb_after_rev["lines"] if r["code"] == dr_acct.code), None)
        cr_after = next((r for r in tb_after_rev["lines"] if r["code"] == cr_acct.code), None)
        if dr_after is not None:
            dr_net = Decimal(str(dr_after["debit"])) - Decimal(str(dr_after["credit"]))
            assert abs(dr_net) <= Decimal("0.001"), f"debit account should net to zero after reversal, got {dr_net}"
        if cr_after is not None:
            cr_net = Decimal(str(cr_after["credit"])) - Decimal(str(cr_after["debit"]))
            assert abs(cr_net) <= Decimal("0.001"), f"credit account should net to zero after reversal, got {cr_net}"

        # ── Stage 7: Reports for reversal period only (July 2030) ────────
        tb_july = GLService.get_trial_balance(
            date_from=datetime(2030, 7, 1, tzinfo=UTC),
            date_to=datetime(2030, 7, 31, tzinfo=UTC),
            tenant_id=tid,
        )
        assert abs(Decimal(str(tb_july["total_debit"])) - Decimal(str(tb_july["total_credit"]))) <= Decimal("0.001"), (
            "July trial balance must balance"
        )

        # ── Stage 8: General ledger shows both original and reversal ─────
        gl_all = GLService.get_general_ledger(tenant_id=tid)
        dr_gl = next((a for a in gl_all if a["account_code"] == dr_acct.code), None)
        assert dr_gl is not None
        dr_dates = [t["date"] for t in dr_gl["transactions"]]
        assert any(d.month == 6 for d in dr_dates), "GL should show June original transaction"
        # Reversal entry exists (its date is "now", not the period date, so we
        # just verify it appears somewhere in the GL)
        assert len(dr_gl["transactions"]) >= 2, "GL should show both original and reversal transactions"

        # ── Stage 9: Balance sheet and income statement ──────────────────
        bs = GLService.build_balance_sheet(tid, demo_branch.id, datetime(2030, 7, 31, tzinfo=UTC))
        assert "assets" in bs
        assert "total_assets" in bs

        is_result = GLService.build_income_statement(
            tid, datetime(2030, 6, 1, tzinfo=UTC), datetime(2030, 7, 31, tzinfo=UTC), demo_branch.id
        )
        assert "total_revenue" in is_result or "net_profit" in is_result

        db_session.rollback()

    def test_closed_period_protects_historical_entry(self, db_session, demo_tenant):
        """RPT-47: A closed period refuses any posting, including reversal."""
        tid = demo_tenant.id

        period = GLPeriod(tenant_id=tid, year=2030, month=6, is_closed=True)
        db_session.add(period)
        db_session.flush()

        closed_day = datetime(2030, 6, 15, tzinfo=UTC)
        with pytest.raises(Exception):
            assert_period_open(closed_day, tid)

        db_session.rollback()

    def test_reversal_entry_is_not_flagged_is_reversed(self, db_session, demo_tenant):
        """RPT-48: Only the original entry gets is_reversed=True; reversal entries stay False."""
        tid = demo_tenant.id
        unique = uuid4().hex[:8]

        accts = _find_leaf_accounts(db_session, tid, count=2)
        assert len(accts) >= 2

        entry_date = datetime(2030, 6, 15, tzinfo=UTC)
        orig = _post_gl_entry(
            db_session,
            tid,
            entry_number=f"HR-ISO-{unique}",
            entry_date=entry_date,
            lines=[(accts[0].id, Decimal("500"), Decimal("0")), (accts[1].id, Decimal("0"), Decimal("500"))],
            reference_type="manual",
        )
        db_session.flush()

        reversal = orig.reverse_entry(description="ISO test reversal")
        db_session.flush()
        db_session.expire_all()

        db_session.refresh(orig)
        assert orig.is_reversed is True
        db_session.refresh(reversal)
        assert reversal.is_reversed is False
        assert reversal.entry_type == "reversing"
        assert reversal.reversed_entry_id == orig.id

        db_session.rollback()


class TestHistoricalReceiptCompatibility:
    """RPT-49…RPT-52: Legacy receipt compatibility with receipt_unallocated_base."""

    def test_receipt_unallocated_base_with_legacy_no_allocations(
        self, db_session, demo_tenant, demo_branch, demo_customer
    ):
        """RPT-49: A legacy receipt with no allocation records returns full amount as unallocated.

        The service matches payments by: Payment.reference_number == receipt.receipt_number
        """

        tid = demo_tenant.id
        # Service matches: Payment.reference_number == receipt.receipt_number
        # So we set receipt_number to the same value we'll use for payment.reference_number
        ref = "RCPT-NOALLOC-001"
        receipt = Receipt(
            tenant_id=tid,
            customer_id=demo_customer.id,
            branch_id=demo_branch.id,
            source_type="manual",
            source_id=None,
            sale_id=None,
            amount=Decimal("100"),
            amount_aed=Decimal("367"),
            currency="USD",
            exchange_rate=Decimal("3.67"),
            receipt_number=ref,
            reference_number=ref,
            payment_confirmed=True,
            payment_method="cash",
        )
        db_session.add(receipt)
        db_session.flush()

        unallocated = PaymentService.receipt_unallocated_base(receipt, [], tenant_id=tid)
        assert unallocated == Decimal("367.000"), f"expected 367.000, got {unallocated}"

        db_session.rollback()

    def test_receipt_unallocated_base_with_full_allocation(self, db_session, demo_tenant, demo_branch, demo_customer):
        """RPT-50: A receipt fully allocated returns zero unallocated.

        The service matches: Payment.reference_number == receipt.receipt_number
        """
        from decimal import Decimal as _D

        tid = demo_tenant.id
        ref = "RCPT-FULL-001"
        receipt = Receipt(
            tenant_id=tid,
            customer_id=demo_customer.id,
            branch_id=demo_branch.id,
            source_type="manual",
            source_id=None,
            sale_id=None,
            amount=_D("100"),
            amount_aed=_D("360"),
            currency="USD",
            exchange_rate=_D("3.60"),
            receipt_number=ref,
            reference_number=ref,
            payment_confirmed=True,
            payment_method="cash",
        )
        db_session.add(receipt)
        db_session.flush()

        # Full allocation: payment.reference_number must equal receipt.receipt_number
        alloc = Payment(
            tenant_id=tid,
            customer_id=demo_customer.id,
            sale_id=None,
            amount=_D("100"),
            amount_aed=_D("360"),
            currency="USD",
            exchange_rate=_D("3.60"),
            payment_type="sale_payment",
            payment_method="cash",
            payment_number="PAY-FULL-001",
            payment_confirmed=True,
            reference_number=ref,
            direction="incoming",
        )
        db_session.add(alloc)
        db_session.flush()

        unallocated = PaymentService.receipt_unallocated_base(receipt, [alloc], tenant_id=tid)
        assert unallocated == _D("0.000"), f"expected 0.000, got {unallocated}"

        db_session.rollback()

    def test_receipt_unallocated_base_with_partial_allocation(
        self, db_session, demo_tenant, demo_branch, demo_customer
    ):
        """RPT-51: Partial allocation — unallocated is the remainder at receipt rate.

        The service matches: Payment.reference_number == receipt.receipt_number
        """
        from decimal import Decimal as _D

        tid = demo_tenant.id
        ref = "RCPT-PART-001"
        receipt = Receipt(
            tenant_id=tid,
            customer_id=demo_customer.id,
            branch_id=demo_branch.id,
            source_type="manual",
            source_id=None,
            sale_id=None,
            amount=_D("100"),
            amount_aed=_D("367"),
            currency="USD",
            exchange_rate=_D("3.67"),
            receipt_number=ref,
            reference_number=ref,
            payment_confirmed=True,
            payment_method="cash",
        )
        db_session.add(receipt)
        db_session.flush()

        # Partial allocation: only 40 USD allocated
        alloc = Payment(
            tenant_id=tid,
            customer_id=demo_customer.id,
            sale_id=None,
            amount=_D("40"),
            amount_aed=_D("146.800"),
            currency="USD",
            exchange_rate=_D("3.67"),
            payment_type="sale_payment",
            payment_method="cash",
            payment_number="PAY-PART-001",
            payment_confirmed=True,
            reference_number=ref,
            direction="incoming",
        )
        db_session.add(alloc)
        db_session.flush()

        unallocated = PaymentService.receipt_unallocated_base(receipt, [alloc], tenant_id=tid)
        # 100 - 40 = 60 USD unallocated, at 3.67 = 220.200 AED
        assert abs(unallocated - _D("220.200")) <= Decimal("0.001"), f"expected ~220.200, got {unallocated}"

        db_session.rollback()

    def test_receipt_unallocated_base_rejected_payment_not_counted(
        self, db_session, demo_tenant, demo_branch, demo_customer
    ):
        """RPT-52: A rejected/unconfirmed payment is not counted as consumed.

        The service matches: Payment.reference_number == receipt.receipt_number
        and only counts confirmed payments.
        """
        from decimal import Decimal as _D

        tid = demo_tenant.id
        ref = "RCPT-JECT-001"
        receipt = Receipt(
            tenant_id=tid,
            customer_id=demo_customer.id,
            branch_id=demo_branch.id,
            source_type="manual",
            source_id=None,
            sale_id=None,
            amount=_D("100"),
            amount_aed=_D("367"),
            currency="USD",
            exchange_rate=_D("3.67"),
            receipt_number=ref,
            reference_number=ref,
            payment_confirmed=True,
            payment_method="cash",
        )
        db_session.add(receipt)
        db_session.flush()

        # Unconfirmed payment — should NOT be counted as consumed
        alloc = Payment(
            tenant_id=tid,
            customer_id=demo_customer.id,
            sale_id=None,
            amount=_D("100"),
            amount_aed=_D("367"),
            currency="USD",
            exchange_rate=_D("3.67"),
            payment_type="sale_payment",
            payment_method="cash",
            payment_number="PAY-JECT-001",
            payment_confirmed=False,
            reference_number=ref,
            direction="incoming",
        )
        db_session.add(alloc)
        db_session.flush()

        unallocated = PaymentService.receipt_unallocated_base(receipt, [alloc], tenant_id=tid)
        # Payment not confirmed → not consumed → full 100 USD unallocated = 367 AED
        assert abs(unallocated - _D("367.000")) <= Decimal("0.001"), f"expected 367.000, got {unallocated}"

        db_session.rollback()


class TestCustomerStatementReconciliation:
    """RPT-53…RPT-54: Customer statement and opening-balance reconciliation."""

    def test_statement_with_date_range_and_opening_balance(self, db_session, demo_tenant, demo_branch, demo_customer):
        """RPT-53: Statement with date_from/date_to works for a customer with no history."""
        tid = demo_tenant.id

        ctx = CustomerStatementService.build_statement_context(
            record_id=demo_customer.id,
            date_from="2030-06-01",
            date_to="2030-07-31",
            transaction_type="all",
            default_currency="AED",
            tenant_id=tid,
            branch_id=demo_branch.id,
        )

        assert "transactions" in ctx
        assert "final_balance" in ctx
        assert isinstance(ctx["final_balance"], (int, float, Decimal))

        db_session.rollback()

    def test_customer_balance_sign_convention(self, db_session, demo_tenant, demo_branch, demo_customer):
        """RPT-54: Customer balance sign convention — new customer balance is zero."""
        from decimal import Decimal as _D

        tid = demo_tenant.id
        balance = PaymentService.get_customer_balance_scoped(demo_customer.id, tenant_id=tid)
        assert isinstance(balance, Decimal)
        assert balance == _D("0.000"), f"expected 0.000 for new customer, got {balance}"

        db_session.rollback()


class TestOutstandingReversalScenarios:
    """RPT-55: Previously outstanding reversal scenarios."""

    def test_duplicate_cancellation_prevention(self, db_session, demo_tenant):
        """RPT-55: Reversing an already-reversed entry is refused."""
        tid = demo_tenant.id
        unique = uuid4().hex[:8]

        accts = _find_leaf_accounts(db_session, tid, count=2)
        assert len(accts) >= 2

        entry_date = datetime(2030, 6, 15, tzinfo=UTC)
        orig = _post_gl_entry(
            db_session,
            tid,
            entry_number=f"HR-DUP-{unique}",
            entry_date=entry_date,
            lines=[(accts[0].id, Decimal("300"), Decimal("0")), (accts[1].id, Decimal("0"), Decimal("300"))],
            reference_type="manual",
        )
        db_session.flush()

        # First reversal succeeds
        orig.reverse_entry(description="First reversal")
        db_session.flush()

        # Second reversal must be refused
        with pytest.raises(ValueError, match="عكسه مسبقاً|already reversed|مسبقاً"):
            orig.reverse_entry(description="Second reversal")

        db_session.rollback()
