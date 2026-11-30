"""T-02 — GLTreeBuilder.build() is flush-only.

The chart builder used to open ``atomic_transaction`` when called with
``commit=True`` (the default). Because it is reached from ``ensure_core_accounts``
by ~60 flush-only services, that inner block committed the *whole* session,
including unrelated writes the caller still had pending. These tests pin the
contract after the fix:

* build() never commits, even with ``commit=True`` (the arg is deprecated/ignored);
* created/updated accounts are visible to the caller inside its own transaction;
* a caller rollback discards the chart changes;
* cross-branch liquidity accounts are still created by the builder itself.
"""

from __future__ import annotations

import uuid

from extensions import db
from models import GLAccount, Tenant
from services.gl_tree_builder import CORE_ACCOUNT_CODES, GLTreeBuilder


def _fresh_tenant(db_session, suffix: str) -> Tenant:
    """Create a tenant with no provisioned chart, inside the caller's transaction."""
    tenant = Tenant(
        name=f"W2A {suffix}",
        name_ar="w2a",
        slug=f"w2a-{suffix}",
        email=f"w2a-{suffix}@test.local",
        phone_1="0500000000",
        country="AE",
        subscription_plan="basic",
        default_currency="AED",
        base_currency="AED",
        is_active=True,
    )
    db_session.add(tenant)
    db_session.flush()
    return tenant


class TestBuildIsFlushOnly:
    def test_build_does_not_commit_even_with_commit_true(self, app, db_session, sample_tenant, mocker):
        """(a) commit=True is accepted but ignored — no commit is issued."""
        with app.app_context():
            commit_spy = mocker.patch.object(db.session, "commit")
            rollback_spy = mocker.patch.object(db.session, "rollback")

            report = GLTreeBuilder.build(sample_tenant.id, commit=True)

            assert report["tenant_id"] == sample_tenant.id
            commit_spy.assert_not_called()
            rollback_spy.assert_not_called()

    def test_commit_false_and_omitted_are_also_flush_only(self, app, db_session, sample_tenant, mocker):
        """The deprecated arg stays optional: None/False/True all behave alike."""
        with app.app_context():
            commit_spy = mocker.patch.object(db.session, "commit")
            for commit_value in (None, False, True):
                GLTreeBuilder.build(sample_tenant.id, commit=commit_value)
            GLTreeBuilder.build(sample_tenant.id)  # omitted entirely
            commit_spy.assert_not_called()

    def test_changes_visible_to_caller_within_transaction(self, app, db_session):
        """(b) flushed accounts are queryable by the caller without a commit."""
        with app.app_context():
            tenant = _fresh_tenant(db_session, uuid.uuid4().hex[:8])

            report = GLTreeBuilder.build(tenant.id, commit=True)
            assert report["created"], "a brand-new chart must create accounts"
            assert report["success"] is True

            # No commit happened, yet the same transaction sees the flushed rows.
            codes = {row.code for row in GLAccount.query.filter_by(tenant_id=tenant.id).all()}
            assert CORE_ACCOUNT_CODES.issubset(codes)

    def test_caller_rollback_discards_chart_changes(self, app, db_session):
        """(c) the caller's rollback unwinds the chart — proof build never committed."""
        with app.app_context():
            tenant = _fresh_tenant(db_session, uuid.uuid4().hex[:8])
            tenant_id = tenant.id

            GLTreeBuilder.build(tenant_id, commit=True)  # even commit=True must not commit
            assert GLAccount.query.filter_by(tenant_id=tenant_id).count() > 0

            db_session.rollback()

            assert GLAccount.query.filter_by(tenant_id=tenant_id).count() == 0

    def test_branch_liquidity_accounts_still_created(self, app, db_session, sample_tenant, sample_branch):
        """(d) _ensure_branch_liquidity_accounts still creates cash/bank accounts."""
        with app.app_context():
            cash_code = GLTreeBuilder._branch_account_code("1110", sample_branch.id)
            bank_code = GLTreeBuilder._branch_account_code("1120", sample_branch.id)

            # The branch-audit listener provisions these on INSERT; delete them
            # so this test exercises GLTreeBuilder's own creation path.
            stale = GLAccount.query.filter(
                GLAccount.tenant_id == sample_tenant.id,
                GLAccount.code.in_([cash_code, bank_code]),
            ).all()
            for account in stale:
                db_session.delete(account)
            db_session.flush()
            assert (
                GLAccount.query.filter(
                    GLAccount.tenant_id == sample_tenant.id,
                    GLAccount.code.in_([cash_code, bank_code]),
                ).count()
                == 0
            )

            report = GLTreeBuilder.build(sample_tenant.id, commit=True)
            created_codes = {item["code"] for item in report["created"]}
            assert cash_code in created_codes
            assert bank_code in created_codes

            cash = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code=cash_code).one()
            bank = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code=bank_code).one()
            assert cash.branch_id == sample_branch.id
            assert cash.liquidity_kind == "cash"
            assert bank.branch_id == sample_branch.id
            assert bank.liquidity_kind == "bank"
