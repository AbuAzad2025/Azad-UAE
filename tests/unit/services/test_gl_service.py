from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from extensions import db
from models import GLAccount, GLJournalEntry, GLJournalLine, GLPeriod
from services.gl_account_resolver import GLMappingError
from services.gl_service import FiscalYearService, GLService


def _balanced_lines(amount=Decimal("100")):
    return [
        {
            "account": "1111",
            "debit": amount,
            "credit": Decimal("0"),
            "description": "cash",
        },
        {
            "account": "4101",
            "debit": Decimal("0"),
            "credit": amount,
            "description": "revenue",
        },
    ]


def _post_entry(entry_id, *, user_id=1):
    """Validate and post a draft journal entry so read methods can find it."""
    from services.advanced_journal_manager import AdvancedJournalEntryManager

    # Pass the entry's own tenant explicitly: privileged journal lookups must
    # never fall back to an unscoped guess, even in tests with no request ctx.
    entry = db.session.get(GLJournalEntry, entry_id)
    tid = getattr(entry, "tenant_id", None)
    AdvancedJournalEntryManager.validate_entry(entry_id=entry_id, validated_by=user_id, tenant_id=tid, commit=False)
    AdvancedJournalEntryManager.post_entry(entry_id=entry_id, posted_by=user_id, tenant_id=tid, commit=False)
    db.session.flush()


class TestPostingHelpers:
    def test_posting_line_with_key(self):
        # New posting_line passes through account and concept_code without resolution
        line = GLService.posting_line("cash", account="1110", concept_code="CASH", debit=50, description="test")
        assert line["account"] == "1110"
        assert line["concept_code"] == "CASH"
        assert line["debit"] == 50

    def test_posting_line_explicit_account(self):
        line = GLService.posting_line("cash", account="9999", debit=1)
        assert line["account"] == "9999"

    def test_payment_debit_concept(self):
        assert GLService.get_payment_debit_concept("cash") == "CASH"
        assert GLService.get_payment_debit_concept("bank_transfer") == "BANK"
        assert GLService.get_payment_debit_concept("cheque") == "CHEQUES_UNDER_COLLECTION"
        assert GLService.get_payment_debit_concept(None) == "CASH"

    def test_payment_credit_concept(self):
        assert GLService.get_payment_credit_concept("cheque") == "DEFERRED_CHEQUES_PAYABLE"
        assert GLService.get_payment_credit_concept("unknown") is None

    def test_customer_credit_concept(self):
        partner = MagicMock(customer_type="partner")
        merchant = MagicMock(customer_type="merchant")
        regular = MagicMock(customer_type="retail")
        assert GLService.get_customer_credit_concept(partner) == "PARTNER_CURRENT_ACCOUNT"
        assert GLService.get_customer_credit_concept(merchant) == "MERCHANT_CURRENT_ACCOUNT"
        assert GLService.get_customer_credit_concept(regular) == "AR"
        assert GLService.get_customer_credit_concept(None) == "AR"


class TestResolveJournalLineAccount:
    def test_missing_account_code_raises(self, sample_tenant):
        with pytest.raises(ValueError, match="required"):
            GLService._resolve_journal_line_account({}, sample_tenant.id)

    def test_unknown_concept_raises(self, sample_tenant):
        with pytest.raises(GLMappingError, match="Unknown GL concept"):
            GLService._resolve_journal_line_account(
                {"concept_code": "NOT_A_REAL_CONCEPT_XYZ"},
                sample_tenant.id,
            )

    def test_legacy_account_resolution(self, db_session, sample_tenant, sample_gl_accounts):
        acct = GLService._resolve_journal_line_account(
            {"account": "1111"},
            sample_tenant.id,
        )
        assert acct.code == "1111"

    def test_inactive_account_raises(self, db_session, sample_tenant, sample_gl_accounts):
        acct = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="1111").first()
        acct.is_active = False
        db_session.flush()
        with pytest.raises(ValueError, match="inactive"):
            GLService._resolve_journal_line_account({"account": "1111"}, sample_tenant.id)

    def test_header_account_raises(self, db_session, sample_tenant, sample_gl_accounts):
        header = GLAccount(
            tenant_id=sample_tenant.id,
            code="1999",
            name="Header",
            type="asset",
            is_header=True,
            is_active=True,
        )
        db_session.add(header)
        db_session.flush()
        with pytest.raises(ValueError, match="header"):
            GLService._resolve_journal_line_account({"account": "1999"}, sample_tenant.id)

    def test_missing_ok_returns_none(self, sample_tenant):
        result = GLService._resolve_journal_line_account(
            {"account": "9999999"},
            sample_tenant.id,
            ensure_core=False,
            missing_ok=True,
        )
        assert result is None


class TestCreateJournalEntry:
    def test_balanced_entry_created(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 15, tzinfo=UTC),
            "Test entry",
            _balanced_lines(),
            tenant_id=sample_tenant.id,
            user_id=1,
        )
        assert entry.total_debit == entry.total_credit
        assert entry.is_posted is False
        assert entry.status == "draft"
        lines = GLJournalLine.query.filter_by(entry_id=entry.id).all()
        assert len(lines) == 2

    def test_unbalanced_raises(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        from services.gl_posting import UnbalancedJournalEntryError

        mocker.patch("services.gl_helpers.assert_period_open")
        bad_lines = [
            {"account": "1111", "debit": Decimal("100"), "credit": Decimal("0")},
            {"account": "4101", "debit": Decimal("0"), "credit": Decimal("50")},
        ]
        with pytest.raises(UnbalancedJournalEntryError):
            GLService.create_journal_entry(
                datetime(2026, 6, 15, tzinfo=UTC),
                "Bad",
                bad_lines,
                tenant_id=sample_tenant.id,
            )

    def test_imbalance_within_currency_tolerance_is_accepted(
        self, db_session, sample_tenant, sample_gl_accounts, mocker
    ):
        # 0.0005 is inside AED's 0.001 window but would be refused for JOD.
        mocker.patch("services.gl_helpers.assert_period_open")
        lines = [
            {"account": "1111", "debit": Decimal("100.0005"), "credit": Decimal("0")},
            {"account": "4101", "debit": Decimal("0"), "credit": Decimal("100")},
        ]
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 15, tzinfo=UTC),
            "Within tolerance",
            lines,
            tenant_id=sample_tenant.id,
            currency="AED",
        )
        assert entry.total_debit - entry.total_credit == Decimal("0.0005")

    def test_imbalance_exceeding_currency_tolerance_is_refused(
        self, db_session, sample_tenant, sample_gl_accounts, mocker
    ):
        from services.gl_posting import UnbalancedJournalEntryError

        mocker.patch("services.gl_helpers.assert_period_open")
        lines = [
            {"account": "1111", "debit": Decimal("100.0005"), "credit": Decimal("0")},
            {"account": "4101", "debit": Decimal("0"), "credit": Decimal("100")},
        ]
        with pytest.raises(UnbalancedJournalEntryError):
            GLService.create_journal_entry(
                datetime(2026, 6, 15, tzinfo=UTC),
                "Outside tolerance",
                lines,
                tenant_id=sample_tenant.id,
                currency="JOD",
                # A missing rate for a foreign currency is itself invalid; this
                # test is about balance tolerance, so supply a valid rate.
                exchange_rate=Decimal("1"),
            )

    def test_wrong_branch_tenant_raises(self, db_session, sample_tenant, sample_branch, sample_gl_accounts, mocker):
        from models import Branch, Tenant

        other = Tenant(
            name="Other",
            name_ar="Other",
            slug="other-gl-test",
            email="other@test.com",
            country="AE",
            is_active=True,
        )
        db_session.add(other)
        db_session.flush()
        foreign = Branch(tenant_id=other.id, name="Foreign", code="FRN", is_main=True)
        db_session.add(foreign)
        db_session.flush()
        mocker.patch("services.gl_helpers.assert_period_open")
        with pytest.raises(GLMappingError, match="belongs to tenant"):
            GLService.create_journal_entry(
                datetime(2026, 6, 1, tzinfo=UTC),
                "Cross tenant",
                _balanced_lines(),
                tenant_id=sample_tenant.id,
                branch_id=foreign.id,
            )


class TestPostEntry:
    def test_converts_with_exchange_rate(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        lines = [
            {"account": "1111", "debit": Decimal("10"), "credit": Decimal("0")},
            {"account": "4101", "debit": Decimal("0"), "credit": Decimal("10")},
        ]
        entry = GLService.post_entry(
            lines,
            description="FX test",
            tenant_id=sample_tenant.id,
            currency="USD",
            exchange_rate=Decimal("3.67"),
        )
        assert entry is not None
        assert entry.exchange_rate == Decimal("3.67")


class TestVatReport:
    def test_tax_disabled_returns_flag(self, db_session, sample_tenant, mocker):
        mocker.patch("utils.tax_settings.is_tax_enabled", return_value=False)
        result = GLService.get_vat_report(tenant_id=sample_tenant.id)
        assert result["tax_disabled"] is True
        assert result["vat_output"] == 0.0

    def test_vat_report_with_postings(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        mocker.patch("utils.tax_settings.is_tax_enabled", return_value=True)
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 1, tzinfo=UTC),
            "VAT out",
            [
                {"account": "2121", "debit": Decimal("0"), "credit": Decimal("50")},
                {"account": "1111", "debit": Decimal("50"), "credit": Decimal("0")},
            ],
            tenant_id=sample_tenant.id,
        )
        _post_entry(entry.id)
        result = GLService.get_vat_report(tenant_id=sample_tenant.id)
        assert result["vat_output"] >= 0.0


class TestReverseEntry:
    def test_reverse_by_reference(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        GLService.create_journal_entry(
            datetime(2026, 6, 1, tzinfo=UTC),
            "Reversible",
            _balanced_lines(Decimal("75")),
            tenant_id=sample_tenant.id,
            reference_type="sale",
            reference_id=42,
        )
        db_session.commit()
        reversed_entries = GLService.reverse_entry("sale", 42, tenant_id=sample_tenant.id)
        assert reversed_entries is not None
        assert len(reversed_entries) >= 1

    def test_reverse_missing_ref_returns_none(self):
        assert GLService.reverse_entry(None, None) is None


class TestLiquidityAccounts:
    def test_get_default_cash(self, db_session, sample_tenant, sample_branch, sample_gl_accounts):
        code = GLService.get_default_liquidity_account(
            "cash",
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
        )
        assert code is not None

    def test_unsupported_kind_raises(self, sample_tenant):
        with pytest.raises(ValueError, match="Unsupported"):
            GLService.get_default_liquidity_account("crypto", tenant_id=sample_tenant.id)

    def test_payment_debit_account_cash(self, db_session, sample_tenant, sample_branch, sample_gl_accounts):
        code = GLService.get_payment_debit_account(
            "cash",
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
        )
        assert code is not None

    def test_payment_debit_cheque_legacy(self, sample_tenant, sample_branch, mocker, sample_gl_accounts):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=False)
        # Legacy mode must still use the dedicated cheque-in-collection account,
        # never a cash drawer, so both flag states post to the same account.
        code = GLService.get_payment_debit_account("cheque", tenant_id=sample_tenant.id, branch_id=sample_branch.id)
        assert code == "1150"

    def test_payment_debit_cheque_without_tenant_raises(self, mocker):
        with pytest.raises(ValueError, match="tenant is required"):
            GLService.get_payment_debit_account("cheque")

    def test_customer_credit_legacy_codes(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=False)
        partner = MagicMock(customer_type="partner")
        merchant = MagicMock(customer_type="merchant")
        assert GLService.get_customer_credit_account(partner, tenant_id=sample_tenant.id) == "2150"
        assert GLService.get_customer_credit_account(merchant, tenant_id=sample_tenant.id) == "2151"
        assert GLService.get_customer_credit_account(None, tenant_id=sample_tenant.id) == "1130"

    def test_payment_credit_account_cheque(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=False)
        code = GLService.get_payment_credit_account("cheque", tenant_id=sample_tenant.id)
        assert code == "2130"


class TestManualEntry:
    def test_create_manual_entry(self, db_session, sample_tenant, sample_user, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        entry = GLService.create_manual_entry(
            "Manual test",
            _balanced_lines(Decimal("25")),
            created_by=sample_user.id,
            branch_id=sample_user.branch_id,
        )
        assert entry.entry_type == "manual"

    def test_create_manual_invalid_account(self, db_session, sample_tenant, sample_user, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        with pytest.raises(ValueError, match="غير موجود"):
            GLService.create_manual_entry(
                "Bad manual",
                [{"account": "ZZZZZZ", "debit": 1, "credit": 0}],
                created_by=sample_user.id,
            )


class TestBalancesAndStatements:
    def test_account_balance_for_branch(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        cash = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="1111").first()
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 1, tzinfo=UTC),
            "Balance test",
            _balanced_lines(Decimal("200")),
            tenant_id=sample_tenant.id,
        )
        _post_entry(entry.id)
        balance = GLService.get_account_balance_for_branch(cash.id, tenant_id=sample_tenant.id)
        assert balance is not None

    def test_missing_account_returns_none(self, mocker):
        mocker.patch("services.gl_service.db.session.get", return_value=None)
        assert GLService.get_account_balance_for_branch(999999) is None

    def test_account_statement(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        cash = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="1111").first()
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 10, tzinfo=UTC),
            "Statement",
            _balanced_lines(Decimal("150")),
            tenant_id=sample_tenant.id,
        )
        _post_entry(entry.id)
        stmt = GLService.get_account_statement(
            cash.id,
            date_from=date(2026, 6, 1),
            date_to=date(2026, 6, 30),
            tenant_id=sample_tenant.id,
        )
        assert "transactions" in stmt
        assert stmt["closing_balance"] is not None

    def test_general_ledger(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 5, tzinfo=UTC),
            "GL",
            _balanced_lines(),
            tenant_id=sample_tenant.id,
        )
        _post_entry(entry.id)
        ledger = GLService.get_general_ledger(
            date_from=date(2026, 6, 1),
            date_to=date(2026, 6, 30),
            tenant_id=sample_tenant.id,
        )
        assert isinstance(ledger, list)
        assert any(item["account_code"] == "1111" for item in ledger)

    def test_partner_ledger(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        from models import Partner

        mocker.patch("services.gl_helpers.assert_period_open")
        partner = Partner(tenant_id=sample_tenant.id, name="Ledger Partner", code="LP1")
        db_session.add(partner)
        db_session.flush()
        lines = [
            {
                "account": "1131",
                "debit": Decimal("50"),
                "credit": Decimal("0"),
                "partner_id": partner.id,
            },
            {"account": "4101", "debit": Decimal("0"), "credit": Decimal("50")},
        ]
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 8, tzinfo=UTC),
            "Partner",
            lines,
            tenant_id=sample_tenant.id,
        )
        _post_entry(entry.id)
        result = GLService.get_partner_ledger(partner.id, tenant_id=sample_tenant.id)
        assert result["partner_id"] == partner.id
        assert len(result["transactions"]) >= 1


class TestTrialBalanceAndTree:
    def test_trial_balance(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 1, tzinfo=UTC),
            "TB",
            _balanced_lines(Decimal("300")),
            tenant_id=sample_tenant.id,
        )
        _post_entry(entry.id)
        tb = GLService.get_trial_balance(tenant_id=sample_tenant.id)
        assert tb["total_debit"] == tb["total_credit"]

    def test_accounts_tree(self, db_session, sample_tenant, sample_gl_accounts):
        tree = GLService.get_accounts_tree(tenant_id=sample_tenant.id)
        assert isinstance(tree, list)

    def test_ensure_core_accounts(self, db_session, sample_tenant):
        report = GLService.ensure_core_accounts(tenant_id=sample_tenant.id)
        assert "created" in report
        assert "accounts" in report and isinstance(report["accounts"], dict)
        assert report["accounts"], "ensure_core_accounts should return created accounts mapping"

    def test_validate_account_tree(self, db_session, sample_tenant, sample_gl_accounts):
        result = GLService.validate_account_tree(tenant_id=sample_tenant.id)
        assert result is not None


class TestAccountCodeForConcept:
    def test_fallback_key(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.resolve_gl_account", return_value=None)
        with pytest.raises(GLMappingError):
            GLService.get_account_code_for_concept(
                "SALES_REVENUE",
                tenant_id=sample_tenant.id,
            )

    def test_no_mapping_raises(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.resolve_gl_account", return_value=None)
        with pytest.raises(GLMappingError):
            GLService.get_account_code_for_concept("UNKNOWN_XYZ", tenant_id=sample_tenant.id)


class TestResolveLiquidityBranch:
    def test_given_branch_wins(self, sample_tenant):
        assert GLService.resolve_liquidity_branch("cash", 42, sample_tenant.id) == 42

    def test_unknown_kind_refused(self, sample_tenant):
        with pytest.raises(ValueError, match="kind|liquidity"):
            GLService.resolve_liquidity_branch("crypto", None, sample_tenant.id)

    def test_no_tenant_returns_none(self):
        assert GLService.resolve_liquidity_branch("cash", None, None) is None

    def test_single_branch_candidate_returns_its_branch(self, db_session, sample_tenant, sample_branch):
        # the fixture tenant has exactly one branch, and the branch audit
        # listener created its 1110-B... cash box - the only candidate
        assert GLService.resolve_liquidity_branch("cash", None, sample_tenant.id) == sample_branch.id

    def test_two_candidates_stay_ambiguous(self, db_session, sample_tenant, sample_branch):
        from tests.factories import BranchFactory

        BranchFactory(tenant=sample_tenant)
        db_session.commit()
        assert GLService.resolve_liquidity_branch("cash", None, sample_tenant.id) is None

    def test_branchless_tenant_scope_account_returns_none(self, db_session, sample_tenant):
        # tenant-scope liquidity rows are rare but valid; they post with branch None
        from models import GLAccount

        GLAccount.query.filter_by(tenant_id=sample_tenant.id, liquidity_kind="cash").update({"branch_id": None})
        db_session.commit()
        # exactly one tenant-scope cash row, and it belongs to no branch
        assert GLService.resolve_liquidity_branch("cash", None, sample_tenant.id) is None

    def test_liquidity_destination_falls_back_when_the_resolver_errors(self, sample_tenant, mocker):
        mocker.patch(
            "services.gl_service.GLService.resolve_liquidity_branch",
            side_effect=RuntimeError("boom"),
        )
        from services.payment_service import PaymentService

        assert PaymentService._liquidity_destination_branch("cash", None, sample_tenant.id) is None

    def test_liquidity_destination_passes_branch_through_for_other_methods(self, sample_tenant):
        from services.payment_service import PaymentService

        assert PaymentService._liquidity_destination_branch("cheque", 7, sample_tenant.id) == 7

    def test_liquidity_destination_stamps_the_single_drawer(self, sample_tenant, sample_branch):
        from services.payment_service import PaymentService

        assert PaymentService._liquidity_destination_branch("cash", None, sample_tenant.id) == sample_branch.id
        assert PaymentService._liquidity_destination_branch("bank_transfer", None, sample_tenant.id) == sample_branch.id


class TestReconciliationCheck:
    def test_reconciliation_returns_structure(
        self,
        db_session,
        sample_tenant,
        sample_gl_accounts,
        sample_customer,
        sample_supplier,
    ):
        result = GLService.reconciliation_check(tenant_id=sample_tenant.id)
        assert "ar_gl_balance" in result
        assert "ap_gl_balance" in result
        assert "ar_difference" in result


class TestPaymentConceptsExtended:
    def test_payment_credit_bank(self):
        assert GLService.get_payment_credit_concept("bank_transfer") == "BANK"
        assert GLService.get_payment_credit_concept("card") == "BANK"

    def test_payment_debit_bank_methods(self):
        assert GLService.get_payment_debit_concept("bank") == "BANK"
        assert GLService.get_payment_debit_concept("card") == "BANK"


class TestDynamicMappingPaths:
    def test_resolve_with_dynamic_mapping_account_code_only_falls_back(self, sample_tenant, mocker):
        """A posting that names only an account code is not refused.

        The dynamic mapping governs the postings that name a *concept*: a
        concept the tenant has not mapped is refused, because posting it
        somewhere else would be money in the wrong account. A posting that
        names only an account code is the legacy vocabulary - a branch cash
        box, for instance, which is not a concept at all - and it is posted to
        the account it names, exactly as it was before the feature existed.
        Refusing it would break every call site that has not been converted,
        and the production default is on.
        """
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        mocker.patch("services.gl_service.resolve_gl_account", return_value=None)
        account = GLService._resolve_journal_line_account(
            {"account": "1111"},
            sample_tenant.id,
        )
        assert account is not None

    def test_resolve_with_dynamic_mapping_unmapped_concept_raises(self, sample_tenant, mocker):
        """A concept the tenant has not mapped is still refused."""
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        mocker.patch("services.gl_service.resolve_gl_account", return_value=None)
        with pytest.raises(GLMappingError, match="No approved GL concept"):
            GLService._resolve_journal_line_account(
                {"account": "1111", "concept_code": "AR"},
                sample_tenant.id,
            )

    def test_get_customer_credit_dynamic_mapping(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        acct = MagicMock(code="1131")
        mocker.patch("services.gl_service.resolve_gl_account", return_value=acct)
        code = GLService.get_customer_credit_account(None, tenant_id=sample_tenant.id)
        assert code == "1131"

    def test_get_customer_credit_dynamic_missing_falls_back(self, sample_tenant, mocker):
        """A concept the tenant has not mapped degrades to the static code.

        This helper picks the account code; it does not decide whether the
        posting is allowed. When the tenant's mapping cannot be resolved it
        hands back the documented static account - the one the legacy path
        used - exactly as its sibling ``get_account_code_for_concept``
        does. Raising here aborted the whole document before the posting
        boundary could apply its own rule, and the rule lives there.

        The rail is untouched by the fallback: every caller pairs this code
        with the concept on the same journal line, and a line that names a
        concept nobody mapped is refused when it is posted. So the helper
        degrades, and the refusal still happens one layer down - which is
        what ``test_resolve_with_dynamic_mapping_unmapped_concept_raises``
        above pins.
        """
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)

        # (a) The resolver refuses: the tenant has no mapping for the
        #     concept. The helper degrades instead of propagating.
        mocker.patch(
            "services.gl_service.resolve_gl_account",
            side_effect=GLMappingError(
                tenant_id=sample_tenant.id,
                concept_code="AR",
                branch_id=None,
                issue="No active GL account mapping exists for this concept.",
            ),
        )
        code = GLService.get_customer_credit_account(None, tenant_id=sample_tenant.id)
        assert code == "1130" == "1130"

        # (b) The resolver hands back nothing at all - same outcome.
        mocker.patch("services.gl_service.resolve_gl_account", return_value=None)
        code = GLService.get_customer_credit_account(None, tenant_id=sample_tenant.id)
        assert code == "1130" == "1130"

    def test_get_customer_credit_dynamic_missing_falls_back_per_customer_type(self, sample_tenant, mocker):
        """The degraded code is the one that carries that customer's credit.

        The fallback is not one code for everybody: a trade customer's
        balance sits on the receivable, a partner's on the partner current
        account and a merchant's on the merchants-payable account. A
        degradation that ignored the customer type would post a partner's
        balance into the trade receivable - the same wrong-account defect
        the dynamic mapping exists to prevent, one layer up.
        """
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        mocker.patch("services.gl_service.resolve_gl_account", return_value=None)

        partner = MagicMock(customer_type="partner")
        merchant = MagicMock(customer_type="merchant")

        partner_code = GLService.get_customer_credit_account(partner, tenant_id=sample_tenant.id)
        assert partner_code == "2150" == "2150"

        merchant_code = GLService.get_customer_credit_account(merchant, tenant_id=sample_tenant.id)
        assert merchant_code == "2151" == "2151"

    def test_cheque_debit_dynamic_mapping(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        acct = MagicMock(code="1150")
        mocker.patch("services.gl_service.resolve_gl_account", return_value=acct)
        assert GLService.get_payment_debit_account("cheque", tenant_id=sample_tenant.id) == "1150"

    def test_cheque_debit_dynamic_missing_raises(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        mocker.patch("services.gl_service.resolve_gl_account", return_value=None)
        with pytest.raises(GLMappingError):
            GLService.get_payment_debit_account("cheque", tenant_id=sample_tenant.id)


class TestManualEntryNotes:
    def test_manual_entry_with_notes_commits(self, db_session, sample_tenant, sample_user, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        entry = GLService.create_manual_entry(
            "Noted entry",
            _balanced_lines(Decimal("10")),
            created_by=sample_user.id,
            branch_id=sample_user.branch_id,
            notes="audit note",
        )
        assert entry.notes == "audit note"


class TestVatAndTrialFilters:
    def test_vat_report_with_branch_filter(self, db_session, sample_tenant, sample_branch, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        mocker.patch("utils.tax_settings.is_tax_enabled", return_value=True)
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 2, tzinfo=UTC),
            "Branch VAT",
            [
                {"account": "2121", "debit": Decimal("0"), "credit": Decimal("20")},
                {"account": "1111", "debit": Decimal("20"), "credit": Decimal("0")},
            ],
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
        )
        _post_entry(entry.id)
        result = GLService.get_vat_report(tenant_id=sample_tenant.id, branch_id=sample_branch.id)
        assert "vat_output" in result

    def test_trial_balance_with_date_range(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        entry = GLService.create_journal_entry(
            datetime(2026, 5, 1, tzinfo=UTC),
            "Dated TB",
            _balanced_lines(Decimal("40")),
            tenant_id=sample_tenant.id,
        )
        _post_entry(entry.id)
        tb = GLService.get_trial_balance(
            date_from=date(2026, 5, 1),
            date_to=date(2026, 5, 31),
            tenant_id=sample_tenant.id,
        )
        assert tb["total_debit"] >= 0


class TestLiquidityEdgeCases:
    def test_multiple_cash_accounts_requires_branch(self, db_session, sample_tenant, sample_gl_accounts):
        cash_accounts = GLAccount.query.filter_by(
            tenant_id=sample_tenant.id,
            liquidity_kind="cash",
            is_active=True,
            is_header=False,
        ).all()
        if len(cash_accounts) > 1:
            with pytest.raises(ValueError, match="branch_id is required"):
                GLService.get_default_liquidity_account("cash", tenant_id=sample_tenant.id)
        else:
            with pytest.raises(ValueError):
                GLService.get_default_liquidity_account("cash", tenant_id=sample_tenant.id)

    def test_payment_credit_bank_path(self, db_session, sample_tenant, sample_branch, sample_gl_accounts, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=False)
        code = GLService.get_payment_credit_account(
            "bank_transfer", tenant_id=sample_tenant.id, branch_id=sample_branch.id
        )
        assert code is not None


class TestEnsureCoreLogging:
    def test_ensure_core_accounts_logs_changes(self, db_session, sample_tenant, mocker):
        mocker.patch(
            "services.gl_service.GLTreeBuilder.build",
            return_value={
                "created": [{"code": "9999"}],
                "updated": [],
                "converted": [],
                "deactivated": [],
            },
        )
        mock_logger = mocker.patch("flask.current_app.logger")
        GLService.ensure_core_accounts(tenant_id=sample_tenant.id)
        mock_logger.info.assert_called_once()


class TestGlServiceCoverageGaps:
    def test_payment_credit_concept_cash_and_bank(self):
        assert GLService.get_payment_credit_concept("cash") == "CASH"
        assert GLService.get_payment_credit_concept("bank") == "BANK"

    def test_ensure_core_and_validate_tree_resolve_tenant(self, sample_tenant, mocker):
        mocker.patch("services.gl_helpers.resolve_tenant_id", return_value=sample_tenant.id)
        mocker.patch(
            "services.gl_service.GLTreeBuilder.build",
            return_value={
                "created": [],
                "updated": [],
                "converted": [],
                "deactivated": [],
            },
        )
        mocker.patch("services.gl_service.GLTreeBuilder.validate_tree", return_value={"ok": True})
        assert GLService.ensure_core_accounts(tenant_id=None)["created"] == []
        assert GLService.validate_account_tree(tenant_id=None) == {"ok": True}

    def test_resolve_non_posting_concept_raises(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        with pytest.raises(GLMappingError, match="Non-posting"):
            GLService._resolve_journal_line_account(
                {"concept_code": "LANDED_COST"},
                sample_tenant.id,
            )

    def test_resolve_liquidity_missing_account_code(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        with pytest.raises(GLMappingError, match="explicit GL account"):
            GLService._resolve_journal_line_account(
                {"concept_code": "CASH"},
                sample_tenant.id,
                branch_id=1,
            )

    def test_resolve_liquidity_wrong_kind(self, db_session, sample_tenant, sample_branch, sample_gl_accounts, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        acct = GLAccount(
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
            code="LCASH1",
            name="Cash Branch",
            type="asset",
            liquidity_kind="bank",
            is_active=True,
            is_header=False,
        )
        db_session.add(acct)
        db_session.flush()
        with pytest.raises(GLMappingError, match="liquidity_kind"):
            GLService._resolve_journal_line_account(
                {"concept_code": "CASH", "account_code": "LCASH1"},
                sample_tenant.id,
                branch_id=sample_branch.id,
            )

    def test_resolve_liquidity_success(self, db_session, sample_tenant, sample_branch, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        acct = GLAccount(
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
            code="LCASH2",
            name="Cash OK",
            type="asset",
            liquidity_kind="cash",
            is_active=True,
            is_header=False,
        )
        db_session.add(acct)
        db_session.flush()
        resolved = GLService._resolve_journal_line_account(
            {"concept_code": "CASH", "account_code": "LCASH2"},
            sample_tenant.id,
            branch_id=sample_branch.id,
        )
        assert resolved.code == "LCASH2"

    def test_resolve_record_requires_explicit_flag(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        with pytest.raises(GLMappingError, match="explicit_account_allowed"):
            GLService._resolve_journal_line_account(
                {"concept_code": "FIXED_ASSET_ASSET", "account_code": "1240"},
                sample_tenant.id,
            )

    def test_resolve_record_missing_account_code(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        with pytest.raises(GLMappingError, match="explicit GL account code"):
            GLService._resolve_journal_line_account(
                {"concept_code": "FIXED_ASSET_ASSET", "explicit_account_allowed": True},
                sample_tenant.id,
            )

    def test_resolve_record_explicit_not_found(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        with pytest.raises(GLMappingError, match="does not exist"):
            GLService._resolve_journal_line_account(
                {
                    "concept_code": "FIXED_ASSET_ASSET",
                    "account_code": "NOPE999",
                    "explicit_account_allowed": True,
                },
                sample_tenant.id,
            )

    def test_resolve_explicit_inactive_header_branch_errors(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        mocker,
    ):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        inactive = GLAccount(
            tenant_id=sample_tenant.id,
            code="INACT1",
            name="Inactive",
            type="asset",
            is_active=False,
            is_header=False,
        )
        header = GLAccount(
            tenant_id=sample_tenant.id,
            code="HEAD1",
            name="Header",
            type="asset",
            is_active=True,
            is_header=True,
        )
        branched = GLAccount(
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
            code="BRAC1",
            name="Branched",
            type="asset",
            is_active=True,
            is_header=False,
        )
        db_session.add_all([inactive, header, branched])
        db_session.flush()
        with pytest.raises(GLMappingError, match="inactive"):
            GLService._resolve_journal_line_account(
                {
                    "concept_code": "FIXED_ASSET_ASSET",
                    "account_code": "INACT1",
                    "explicit_account_allowed": True,
                },
                sample_tenant.id,
            )
        with pytest.raises(GLMappingError, match="header"):
            GLService._resolve_journal_line_account(
                {
                    "concept_code": "FIXED_ASSET_ASSET",
                    "account_code": "HEAD1",
                    "explicit_account_allowed": True,
                },
                sample_tenant.id,
            )
        with pytest.raises(GLMappingError, match="does not exist"):
            GLService._resolve_journal_line_account(
                {
                    "concept_code": "FIXED_ASSET_ASSET",
                    "account_code": "BRAC1",
                    "explicit_account_allowed": True,
                },
                sample_tenant.id,
                branch_id=99999,
            )

    def test_resolve_explicit_branch_tenant_mismatch(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        mocker,
    ):
        from models import Branch, Tenant

        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        other = Tenant(
            name="Other GL",
            name_ar="Other",
            slug="other-gl-cov",
            email="o@gl.test",
            country="AE",
            is_active=True,
        )
        db_session.add(other)
        db_session.flush()
        foreign = Branch(tenant_id=other.id, name="Foreign", code="FGN", is_main=True)
        db_session.add(foreign)
        db_session.flush()
        acct = GLAccount(
            tenant_id=sample_tenant.id,
            code="REC1",
            name="Record",
            type="asset",
            is_active=True,
            is_header=False,
        )
        db_session.add(acct)
        db_session.flush()
        with pytest.raises(GLMappingError, match="different tenant"):
            GLService._resolve_journal_line_account(
                {
                    "concept_code": "FIXED_ASSET_ASSET",
                    "account_code": "REC1",
                    "explicit_account_allowed": True,
                },
                sample_tenant.id,
                branch_id=foreign.id,
            )

    def test_resolve_record_branch_mismatch_and_no_branch(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        mocker,
    ):
        from models import Branch

        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        other_branch = Branch(
            tenant_id=sample_tenant.id,
            name="Other Br",
            code="OBR2",
            is_main=False,
        )
        db_session.add(other_branch)
        db_session.flush()
        rec_acct = GLAccount(
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
            code="REC2",
            name="Record Br",
            type="asset",
            is_active=True,
            is_header=False,
        )
        db_session.add(rec_acct)
        db_session.flush()
        with pytest.raises(GLMappingError, match="record mode"):
            GLService._resolve_journal_line_account(
                {
                    "concept_code": "FIXED_ASSET_ASSET",
                    "account_code": "REC2",
                    "explicit_account_allowed": True,
                },
                sample_tenant.id,
                branch_id=other_branch.id,
            )
        with pytest.raises(GLMappingError, match="branch_id is required to be None"):
            GLService._resolve_journal_line_account(
                {
                    "concept_code": "FIXED_ASSET_ASSET",
                    "account_code": "REC2",
                    "explicit_account_allowed": True,
                },
                sample_tenant.id,
            )

    def test_resolve_liquidity_branch_mismatch(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        mocker,
    ):
        from models import Branch

        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        other_branch = Branch(
            tenant_id=sample_tenant.id,
            name="Liq Other",
            code="LBR2",
            is_main=False,
        )
        db_session.add(other_branch)
        db_session.flush()
        liq = GLAccount(
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
            code="LIQ3",
            name="Liq",
            type="asset",
            liquidity_kind="cash",
            is_active=True,
            is_header=False,
        )
        db_session.add(liq)
        db_session.flush()
        with pytest.raises(GLMappingError, match="liquidity mode"):
            GLService._resolve_journal_line_account(
                {"concept_code": "CASH", "account_code": "LIQ3"},
                sample_tenant.id,
                branch_id=other_branch.id,
            )

    def test_resolve_mapping_dynamic_enabled(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        acct = MagicMock(code="4100")
        mocker.patch("services.gl_service.resolve_gl_account", return_value=acct)
        resolved = GLService._resolve_journal_line_account(
            {"concept_code": "SALES_REVENUE"},
            sample_tenant.id,
        )
        assert resolved.code == "4100"

    def test_resolve_dynamic_disabled_concept_resolves(self, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=False)
        acct = MagicMock(code="4100", is_header=False, is_active=True)
        mocker.patch("services.gl_service.resolve_gl_account", return_value=acct)
        resolved = GLService._resolve_journal_line_account(
            {"concept_code": "SALES_REVENUE"},
            sample_tenant.id,
        )
        assert resolved.code == "4100"

    def test_resolve_legacy_ensure_core_creates_account(self, db_session, sample_tenant, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=False)
        mocker.patch("services.gl_service.resolve_gl_account", return_value=None)
        orphan = GLAccount(
            tenant_id=sample_tenant.id,
            code="8888",
            name="Orphan",
            type="asset",
            is_active=True,
            is_header=False,
        )
        db_session.add(orphan)
        db_session.flush()
        mocker.patch("services.gl_helpers.get_account", side_effect=[None, orphan])
        mocker.patch.object(GLService, "ensure_core_accounts", return_value={})
        resolved = GLService._resolve_journal_line_account(
            {"account": "8888"},
            sample_tenant.id,
            ensure_core=True,
        )
        assert resolved.code == "8888"

    def test_create_journal_entry_missing_branch(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        with pytest.raises(GLMappingError, match="does not exist"):
            GLService.create_journal_entry(
                datetime(2026, 6, 1, tzinfo=UTC),
                "No branch",
                _balanced_lines(),
                tenant_id=sample_tenant.id,
                branch_id=99999,
            )

    def test_create_journal_entry_currency_exception_fallback(
        self,
        db_session,
        sample_tenant,
        sample_gl_accounts,
        mocker,
    ):
        mocker.patch("services.gl_helpers.assert_period_open")

        def _get(model, pk):
            if model.__name__ == "Tenant":
                raise RuntimeError("tenant lookup failed")
            return None

        mocker.patch("services.gl_service.db.session.get", side_effect=_get)
        mocker.patch("services.gl_service.resolve_tenant_base_currency", return_value="AED")
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 1, tzinfo=UTC),
            "Currency fallback",
            _balanced_lines(),
            tenant_id=sample_tenant.id,
        )
        assert entry.currency == "AED"

    def test_create_journal_entry_line_branch_errors(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        sample_gl_accounts,
        mocker,
    ):
        from models import Branch, Tenant

        mocker.patch("services.gl_helpers.assert_period_open")
        other = Tenant(
            name="Line Other",
            name_ar="O",
            slug="line-other-gl",
            email="l@t.test",
            country="AE",
            is_active=True,
        )
        db_session.add(other)
        db_session.flush()
        foreign = Branch(tenant_id=other.id, name="Line Foreign", code="LFR", is_main=True)
        db_session.add(foreign)
        db_session.flush()
        lines_missing = [
            {
                "account": "1111",
                "debit": Decimal("10"),
                "credit": Decimal("0"),
                "branch_id": 88888,
            },
            {"account": "4101", "debit": Decimal("0"), "credit": Decimal("10")},
        ]
        with pytest.raises(GLMappingError, match="Line branch"):
            GLService.create_journal_entry(
                datetime(2026, 6, 1, tzinfo=UTC),
                "Bad line branch",
                lines_missing,
                tenant_id=sample_tenant.id,
            )
        lines_cross = [
            {
                "account": "1111",
                "debit": Decimal("10"),
                "credit": Decimal("0"),
                "branch_id": foreign.id,
            },
            {"account": "4101", "debit": Decimal("0"), "credit": Decimal("10")},
        ]
        with pytest.raises(GLMappingError, match="belongs to tenant"):
            GLService.create_journal_entry(
                datetime(2026, 6, 1, tzinfo=UTC),
                "Cross line branch",
                lines_cross,
                tenant_id=sample_tenant.id,
            )

    def test_post_entry_negative_rate_foreign_currency(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        mocker.patch("services.gl_service.resolve_tenant_base_currency", return_value="AED")
        # A foreign-currency entry with an invalid rate must be refused:
        # silently using parity left a balanced entry with wrong amount_aed.
        with pytest.raises(ValueError):
            GLService.post_entry(
                _balanced_lines(Decimal("5")),
                description="Negative rate",
                tenant_id=sample_tenant.id,
                currency="USD",
                exchange_rate=-1,
            )

    def test_vat_report_partial_accounts(self, sample_tenant, mocker):
        mocker.patch("utils.tax_settings.is_tax_enabled", return_value=True)
        mocker.patch(
            "services.gl_service.GLService._resolve_journal_line_account",
            side_effect=[None, MagicMock(id=1)],
        )
        result = GLService.get_vat_report(tenant_id=sample_tenant.id)
        assert result["vat_output"] == 0.0

    def test_vat_report_with_date_filters(
        self,
        db_session,
        sample_tenant,
        sample_gl_accounts,
        mocker,
    ):
        mocker.patch("services.gl_helpers.assert_period_open")
        mocker.patch("utils.tax_settings.is_tax_enabled", return_value=True)
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 3, tzinfo=UTC),
            "VAT dated",
            [
                {"account": "2121", "debit": Decimal("0"), "credit": Decimal("15")},
                {"account": "1111", "debit": Decimal("15"), "credit": Decimal("0")},
            ],
            tenant_id=sample_tenant.id,
        )
        _post_entry(entry.id)
        result = GLService.get_vat_report(
            tenant_id=sample_tenant.id,
            date_from=date(2026, 6, 1),
            date_to=date(2026, 6, 30),
        )
        assert result["vat_output"] >= 0.0

    def test_vat_report_both_accounts_missing(self, sample_tenant, mocker):
        mocker.patch("utils.tax_settings.is_tax_enabled", return_value=True)
        mocker.patch(
            "services.gl_service.GLService._resolve_journal_line_account",
            return_value=None,
        )
        result = GLService.get_vat_report(tenant_id=sample_tenant.id)
        assert result["vat_output"] == 0.0

    def test_reverse_entry_resolves_tenant(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch("services.gl_helpers.assert_period_open")
        mocker.patch("services.gl_helpers.resolve_tenant_id", return_value=sample_tenant.id)
        GLService.create_journal_entry(
            datetime(2026, 6, 1, tzinfo=UTC),
            "Rev",
            _balanced_lines(Decimal("30")),
            tenant_id=sample_tenant.id,
            reference_type="sale",
            reference_id=77,
        )
        db_session.commit()
        reversed_entries = GLService.reverse_entry("sale", 77)
        assert reversed_entries is not None

    def test_default_liquidity_single_account(self, db_session, sample_tenant, mocker):
        mocker.patch.object(GLService, "ensure_core_accounts", return_value={})
        solo = GLAccount(
            tenant_id=sample_tenant.id,
            code="SOLO1",
            name="Solo Cash",
            type="asset",
            liquidity_kind="cash",
            is_active=True,
            is_header=False,
            is_default_liquidity=True,
        )
        db_session.add(solo)
        db_session.flush()
        assert GLService.get_default_liquidity_account("cash", tenant_id=sample_tenant.id) == "SOLO1"

    def test_default_liquidity_branch_missing(self, db_session, sample_tenant, mocker):
        mocker.patch.object(GLService, "ensure_core_accounts", return_value={})
        # a branch this tenant has no default cash account for: the resolver
        # sees no matching row and must refuse, not guess
        with pytest.raises(ValueError, match="branch_id"):
            GLService.get_default_liquidity_account(
                "cash",
                tenant_id=sample_tenant.id,
                branch_id=999999,
            )

    def test_payment_debit_bank_and_default(self, db_session, sample_tenant, sample_branch, mocker):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=False)
        mocker.patch.object(GLService, "get_default_liquidity_account", return_value="1120")
        assert GLService.get_payment_debit_account("bank_transfer", tenant_id=sample_tenant.id) == "1120"
        assert GLService.get_payment_debit_account("card", tenant_id=sample_tenant.id) == "1120"
        assert GLService.get_payment_debit_account("wire", tenant_id=sample_tenant.id) == "1120"

    def test_manual_entry_branch_from_user_and_current_user(
        self,
        db_session,
        sample_tenant,
        sample_user,
        sample_gl_accounts,
        mocker,
    ):
        mocker.patch("services.gl_helpers.assert_period_open")
        entry = GLService.create_manual_entry(
            "User branch",
            _balanced_lines(Decimal("12")),
            created_by=sample_user.id,
        )
        assert entry.branch_id == sample_user.branch_id

        mock_user = MagicMock()
        mock_user.is_authenticated = True
        mock_user.id = sample_user.id
        mock_user.branch_id = sample_user.branch_id
        mocker.patch("flask_login.current_user", mock_user)
        entry2 = GLService.create_manual_entry(
            "Current user branch",
            _balanced_lines(Decimal("8")),
        )
        assert entry2.branch_id == sample_user.branch_id

    def test_account_balance_branch_and_liability(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        sample_gl_accounts,
        mocker,
    ):
        mocker.patch("services.gl_helpers.assert_period_open")
        payable = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="2111").first()
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 4, tzinfo=UTC),
            "Payable",
            [
                {"account": "2111", "debit": Decimal("0"), "credit": Decimal("100")},
                {"account": "1111", "debit": Decimal("100"), "credit": Decimal("0")},
            ],
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
        )
        _post_entry(entry.id)
        balance = GLService.get_account_balance_for_branch(payable.id, branch_id=sample_branch.id)
        assert balance is not None
        assert balance != 0

    def test_account_statement_branch_and_liability(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        sample_gl_accounts,
        mocker,
    ):
        mocker.patch("services.gl_helpers.assert_period_open")
        payable = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="2111").first()
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 6, tzinfo=UTC),
            "Stmt payable",
            [
                {"account": "2111", "debit": Decimal("0"), "credit": Decimal("60")},
                {"account": "1111", "debit": Decimal("60"), "credit": Decimal("0")},
            ],
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
        )
        _post_entry(entry.id)
        stmt = GLService.get_account_statement(
            payable.id,
            date_from=date(2026, 6, 1),
            date_to=date(2026, 6, 30),
            branch_id=sample_branch.id,
        )
        assert stmt["transactions"]
        assert stmt["closing_balance"] is not None

    def test_general_ledger_branch_filter(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        sample_gl_accounts,
        mocker,
    ):
        mocker.patch("services.gl_helpers.assert_period_open")
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 7, tzinfo=UTC),
            "GL branch",
            _balanced_lines(Decimal("45")),
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
        )
        _post_entry(entry.id)
        ledger = GLService.get_general_ledger(
            branch_id=sample_branch.id,
            tenant_id=sample_tenant.id,
        )
        assert isinstance(ledger, list)

    def test_partner_ledger_filters(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        sample_gl_accounts,
        mocker,
    ):
        from models import Partner

        mocker.patch("services.gl_helpers.assert_period_open")
        partner = Partner(tenant_id=sample_tenant.id, name="Filter Partner", code="FP1")
        db_session.add(partner)
        db_session.flush()
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 9, tzinfo=UTC),
            "Partner filt",
            [
                {
                    "account": "1131",
                    "debit": Decimal("25"),
                    "credit": Decimal("0"),
                    "partner_id": partner.id,
                },
                {"account": "4101", "debit": Decimal("0"), "credit": Decimal("25")},
            ],
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
        )
        _post_entry(entry.id)
        result = GLService.get_partner_ledger(
            partner.id,
            date_from=date(2026, 6, 1),
            date_to=date(2026, 6, 30),
            branch_id=sample_branch.id,
            tenant_id=sample_tenant.id,
        )
        assert result["partner_id"] == partner.id

    def test_trial_balance_branch_filter(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        sample_gl_accounts,
        mocker,
    ):
        mocker.patch("services.gl_helpers.assert_period_open")
        entry = GLService.create_journal_entry(
            datetime(2026, 6, 11, tzinfo=UTC),
            "TB branch",
            _balanced_lines(Decimal("55")),
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
        )
        _post_entry(entry.id)
        tb = GLService.get_trial_balance(branch_id=sample_branch.id, tenant_id=sample_tenant.id)
        assert tb["total_debit"] >= 0

    def test_account_code_for_concept_mapping_error_fallback(self, sample_tenant, mocker):
        mocker.patch(
            "services.gl_service.resolve_gl_account",
            side_effect=GLMappingError(
                tenant_id=sample_tenant.id,
                concept_code="SALES_REVENUE",
                branch_id=None,
                issue="fail",
            ),
        )
        with pytest.raises(GLMappingError):
            GLService.get_account_code_for_concept(
                "SALES_REVENUE",
                tenant_id=sample_tenant.id,
            )

    def test_resolve_record_mode_branch_id_none_on_account(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        mocker,
    ):
        from models import Branch

        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        other_branch = Branch(
            tenant_id=sample_tenant.id,
            name="Rec Other",
            code="RBR3",
            is_main=False,
        )
        db_session.add(other_branch)
        db_session.flush()
        rec_acct = GLAccount(
            tenant_id=sample_tenant.id,
            branch_id=other_branch.id,
            code="REC3",
            name="Record Other Br",
            type="asset",
            is_active=True,
            is_header=False,
        )
        db_session.add(rec_acct)
        db_session.flush()
        with pytest.raises(GLMappingError, match="record mode"):
            GLService._resolve_journal_line_account(
                {
                    "concept_code": "FIXED_ASSET_ASSET",
                    "account_code": "REC3",
                    "explicit_account_allowed": True,
                },
                sample_tenant.id,
                branch_id=sample_branch.id,
            )

    def test_post_entry_rejects_zero_rate_for_foreign_currency(
        self, db_session, sample_tenant, sample_gl_accounts, mocker
    ):
        mocker.patch("services.gl_helpers.assert_period_open")
        mocker.patch("services.gl_service.resolve_tenant_base_currency", return_value="AED")
        with pytest.raises(ValueError):
            GLService.post_entry(
                _balanced_lines(Decimal("7")),
                description="Zero rate",
                tenant_id=sample_tenant.id,
                currency="USD",
                exchange_rate=Decimal("0"),
            )

    def test_post_entry_allows_parity_when_currency_is_base(
        self, db_session, sample_tenant, sample_gl_accounts, mocker
    ):
        mocker.patch("services.gl_helpers.assert_period_open")
        mocker.patch("services.gl_service.resolve_tenant_base_currency", return_value="AED")
        entry = GLService.post_entry(
            _balanced_lines(Decimal("7")),
            description="Base currency",
            tenant_id=sample_tenant.id,
            currency="AED",
            exchange_rate=None,
        )
        assert entry.exchange_rate == Decimal("1")

    def test_account_code_for_concept_resolves_mapping(self, sample_tenant, mocker):
        acct = MagicMock(code="4100")
        mocker.patch("services.gl_service.resolve_gl_account", return_value=acct)
        code = GLService.get_account_code_for_concept("SALES_REVENUE", tenant_id=sample_tenant.id)
        assert code == "4100"

    def test_reconciliation_dynamic_concept_line(self, db_session, sample_tenant, sample_gl_accounts, mocker):
        mocker.patch(
            "services.gl_account_resolver.is_dynamic_gl_mapping_enabled",
            return_value=True,
        )
        acct = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="1131").first()
        mocker.patch("services.gl_service.resolve_gl_account", return_value=acct)
        result = GLService.reconciliation_check(tenant_id=sample_tenant.id)
        assert result["ar_gl_balance"] >= 0.0

    def test_reconciliation_legacy_missing_account_returns_zero(
        self,
        db_session,
        sample_tenant,
        mocker,
    ):
        mocker.patch(
            "services.gl_account_resolver.is_dynamic_gl_mapping_enabled",
            return_value=False,
        )
        mocker.patch("services.gl_helpers.get_account", return_value=None)
        result = GLService.reconciliation_check(tenant_id=sample_tenant.id)
        assert result["ar_gl_balance"] == 0.0
        assert result["ap_gl_balance"] == 0.0

    def test_reconciliation_dynamic_with_account(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        sample_gl_accounts,
        sample_customer,
        sample_supplier,
        mocker,
    ):
        mocker.patch(
            "services.gl_account_resolver.is_dynamic_gl_mapping_enabled",
            return_value=True,
        )
        acct = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="1131").first()
        mocker.patch("services.gl_service.resolve_gl_account", return_value=acct)
        result = GLService.reconciliation_check(
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
        )
        assert "ap_difference" in result

    def test_payment_credit_cash_and_default(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        mocker,
    ):
        mocker.patch.object(GLService, "get_default_liquidity_account", return_value="1110")
        assert GLService.get_payment_credit_account("cash", tenant_id=sample_tenant.id) == "1110"
        assert GLService.get_payment_credit_account("wire", tenant_id=sample_tenant.id) == "1110"

    def test_reconciliation_legacy_path(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        sample_gl_accounts,
        sample_customer,
        sample_supplier,
        mocker,
    ):
        mocker.patch(
            "services.gl_account_resolver.is_dynamic_gl_mapping_enabled",
            return_value=False,
        )
        result = GLService.reconciliation_check(tenant_id=sample_tenant.id, branch_id=sample_branch.id)
        assert "ar_difference" in result

    def test_resolve_record_success(
        self,
        db_session,
        sample_tenant,
        sample_branch,
        mocker,
    ):
        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=True)
        rec = GLAccount(
            tenant_id=sample_tenant.id,
            branch_id=sample_branch.id,
            code="FA1",
            name="Fixed Asset",
            type="asset",
            is_active=True,
            is_header=False,
        )
        db_session.add(rec)
        db_session.flush()
        resolved = GLService._resolve_journal_line_account(
            {
                "concept_code": "FIXED_ASSET_ASSET",
                "account_code": "FA1",
                "explicit_account_allowed": True,
            },
            sample_tenant.id,
            branch_id=sample_branch.id,
        )
        assert resolved.code == "FA1"


class TestFiscalYearService:
    """Tests for FiscalYearService (year-end closing)."""

    def test_get_fiscal_year_months_calendar(self, db_session, sample_tenant):
        """Calendar fiscal year (start=1) → Jan-Dec."""
        sample_tenant.fiscal_year_start = 1
        db_session.flush()
        months = FiscalYearService.get_fiscal_year_months(sample_tenant.id, 2025)
        assert months == [
            (2025, 1),
            (2025, 2),
            (2025, 3),
            (2025, 4),
            (2025, 5),
            (2025, 6),
            (2025, 7),
            (2025, 8),
            (2025, 9),
            (2025, 10),
            (2025, 11),
            (2025, 12),
        ]

    def test_get_fiscal_year_months_july_start(self, db_session, sample_tenant):
        """Mid-year fiscal year (start=7) → Jul 2025 to Jun 2026."""
        sample_tenant.fiscal_year_start = 7
        db_session.flush()
        months = FiscalYearService.get_fiscal_year_months(sample_tenant.id, 2025)
        assert months[0] == (2025, 7)
        assert months[-1] == (2026, 6)
        assert len(months) == 12

    def test_validate_periods_closed_success(self, db_session, sample_tenant):
        """All 12 periods closed → no error."""
        sample_tenant.fiscal_year_start = 1
        months = FiscalYearService.get_fiscal_year_months(sample_tenant.id, 2025)
        for y, m in months:
            period = GLPeriod(
                tenant_id=sample_tenant.id,
                year=y,
                month=m,
                is_closed=True,
                closed_at=datetime.now(UTC),
            )
            db_session.add(period)
        db_session.flush()
        open_periods = FiscalYearService.validate_periods_closed(sample_tenant.id, 2025)
        assert open_periods == []

    def test_validate_periods_closed_raises(self, db_session, sample_tenant):
        """Missing period → ValueError."""
        sample_tenant.fiscal_year_start = 1
        # Only close 11 of 12 months
        months = FiscalYearService.get_fiscal_year_months(sample_tenant.id, 2025)
        for y, m in months[:11]:
            period = GLPeriod(
                tenant_id=sample_tenant.id,
                year=y,
                month=m,
                is_closed=True,
                closed_at=datetime.now(UTC),
            )
            db_session.add(period)
        db_session.flush()
        with pytest.raises(ValueError, match="المقفلة"):
            FiscalYearService.validate_periods_closed(sample_tenant.id, 2025)

    def test_calculate_pl_balance(self, db_session, sample_tenant, sample_gl_accounts):
        """P&L balance aggregates revenue and expense accounts."""
        revenue_acct = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="4100").first()
        expense_acct = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="6500").first()
        if not revenue_acct or not expense_acct:
            pytest.skip("GL accounts not seeded")
        pl = FiscalYearService.calculate_pl_balance(sample_tenant.id, 2025)
        assert "net_income" in pl
        assert "total_revenue" in pl
        assert "total_expense" in pl
        assert isinstance(pl["net_income"], Decimal)

    def test_close_fiscal_year_posts_entry(self, db_session, sample_tenant, sample_gl_accounts, sample_user, mocker):
        """close_fiscal_year posts a closing entry to Retained Earnings."""
        sample_tenant.fiscal_year_start = 1
        months = FiscalYearService.get_fiscal_year_months(sample_tenant.id, 2025)
        for y, m in months:
            period = GLPeriod(
                tenant_id=sample_tenant.id,
                year=y,
                month=m,
                is_closed=True,
                closed_at=datetime.now(UTC),
            )
            db_session.add(period)
        db_session.flush()

        revenue_acct = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="4100").first()
        expense_acct = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="6500").first()
        assert revenue_acct and expense_acct, "GL accounts not seeded"

        # Seed a revenue journal entry (credit 4100 = 1000)
        rev_entry = GLJournalEntry(
            tenant_id=sample_tenant.id,
            entry_number="JE-2025-0001",
            entry_date=datetime(2025, 3, 15, tzinfo=UTC),
            description="Test revenue",
            entry_type="auto",
            status="posted",
            total_debit=Decimal("1000"),
            total_credit=Decimal("1000"),
        )
        db_session.add(rev_entry)
        db_session.flush()
        db_session.add(
            GLJournalLine(
                tenant_id=sample_tenant.id,
                entry_id=rev_entry.id,
                account_id=revenue_acct.id,
                debit=Decimal("0"),
                credit=Decimal("1000"),
                amount_aed=Decimal("-1000"),
            )
        )
        # Seed an expense journal entry (debit 6500 = 400)
        exp_entry = GLJournalEntry(
            tenant_id=sample_tenant.id,
            entry_number="JE-2025-0002",
            entry_date=datetime(2025, 6, 10, tzinfo=UTC),
            description="Test expense",
            entry_type="auto",
            status="posted",
            total_debit=Decimal("400"),
            total_credit=Decimal("400"),
        )
        db_session.add(exp_entry)
        db_session.flush()
        db_session.add(
            GLJournalLine(
                tenant_id=sample_tenant.id,
                entry_id=exp_entry.id,
                account_id=expense_acct.id,
                debit=Decimal("400"),
                credit=Decimal("0"),
                amount_aed=Decimal("400"),
            )
        )
        db_session.flush()

        mocker.patch("services.gl_service.is_dynamic_gl_mapping_enabled", return_value=False)

        def _fake_post_or_fail(lines, **kwargs):
            entry = GLJournalEntry(
                tenant_id=sample_tenant.id,
                entry_number="JE-2025-9999",
                entry_date=kwargs.get("date", datetime(2025, 12, 31, tzinfo=UTC)),
                description=kwargs.get("description", "closing"),
                entry_type="auto",
                status="posted",
                total_debit=sum(Decimal(str(ln.get("debit", 0))) for ln in lines),
                total_credit=sum(Decimal(str(ln.get("credit", 0))) for ln in lines),
                created_by=kwargs.get("user_id"),
            )
            db_session.add(entry)
            db_session.flush()
            return entry

        mocker.patch("services.gl_posting.post_or_fail", side_effect=_fake_post_or_fail)

        retained = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="3200").first()
        if not retained:
            retained = GLAccount(
                tenant_id=sample_tenant.id,
                code="3200",
                name="Retained Earnings",
                name_ar="أرباح مرحلة",
                type="equity",
                is_active=True,
                is_header=False,
            )
            db_session.add(retained)
            db_session.flush()

        closing_entry = FiscalYearService.close_fiscal_year(
            sample_tenant.id,
            2025,
            user_id=sample_user.id,
        )
        assert closing_entry is not None
        assert closing_entry.status == "posted"
        # Revenue 1000 - Expense 400 = Net Income 600
        pl = FiscalYearService.calculate_pl_balance(sample_tenant.id, 2025)
        assert pl["total_revenue"] == Decimal("1000")
        assert pl["total_expense"] == Decimal("400")
        assert pl["net_income"] == Decimal("600")
