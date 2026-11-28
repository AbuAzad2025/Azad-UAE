"""AR reconciliation — GL vs operational subledger matching assurance."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest


class TestARGLBalance:
    """_gl_balance — tenant/branch scoped debit-minus-credit."""

    @staticmethod
    def _mock_scalar_chain(mocker, debit_val, credit_val):
        debit_q = MagicMock()
        debit_q.filter.return_value = debit_q
        debit_q.join.return_value = debit_q
        debit_q.scalar.return_value = debit_val

        credit_q = MagicMock()
        credit_q.filter.return_value = credit_q
        credit_q.join.return_value = credit_q
        credit_q.scalar.return_value = credit_val

        session = mocker.patch("services.ar_reconciliation_service.db.session")
        session.query.side_effect = [debit_q, credit_q]
        return debit_q, credit_q

    @pytest.mark.parametrize(
        "tenant_id,branch_id,debit,credit,expected",
        [
            (1, None, "10000", "2500", Decimal("7500")),
            (1, 3, "5000", "5000", Decimal("0")),
            (None, None, "100", "400", Decimal("-300")),
        ],
    )
    def test_gl_balance_scoping(self, mocker, tenant_id, branch_id, debit, credit, expected):
        self._mock_scalar_chain(mocker, debit, credit)
        from services.ar_reconciliation_service import ARReconciliationService

        result = ARReconciliationService._gl_balance(account_id=10, tenant_id=tenant_id, branch_id=branch_id)
        assert result == expected


class TestAROpsUnpaid:
    """_ops_unpaid — partial payments, receipts, overpayment skip."""

    @staticmethod
    def _patch_ops_unpaid_queries(mocker, sales_rows, paid_total, receipts_total):
        def _query(*, scalar=None, rows=None):
            q = MagicMock()
            for method in ("filter", "join", "outerjoin", "group_by", "order_by", "limit", "offset"):
                getattr(q, method).return_value = q
            q.scalar.return_value = scalar
            q.all.return_value = rows if rows is not None else []
            q.subquery.return_value = MagicMock()
            return q

        # The service now aggregates payments in one grouped subquery before
        # joining the sales; mock the five query() calls in that exact order.
        cust_ids_q = _query()
        refs_q = _query()
        receipts_q = _query(scalar=receipts_total)
        payments_q = _query(scalar=paid_total)
        # The fixtures were written for the old per-sale query
        # (sale_id, amount_aed, customer_id); the grouped join now yields
        # (amount_aed, paid_aed) for each aggregated sale.
        sales_q = _query(rows=[(amount, paid_total) for _id, amount, _customer in sales_rows])

        session = mocker.patch("services.ar_reconciliation_service.db.session")
        session.query.side_effect = [cust_ids_q, refs_q, receipts_q, payments_q, sales_q]

    def test_full_payment_zeroes_due(self, mocker):
        self._patch_ops_unpaid_queries(mocker, [(1, Decimal("1000"), 5)], Decimal("1000"), Decimal("0"))

        from services.ar_reconciliation_service import ARReconciliationService

        unpaid = ARReconciliationService._ops_unpaid(1, 2, ("regular",))
        assert unpaid == Decimal("0")

    def test_partial_payment_leaves_residual(self, mocker):
        self._patch_ops_unpaid_queries(mocker, [(2, Decimal("2000"), 7)], Decimal("750"), Decimal("250"))

        from services.ar_reconciliation_service import ARReconciliationService

        unpaid = ARReconciliationService._ops_unpaid(1, None, ("regular",))
        assert unpaid == Decimal("1000")

    def test_currency_fluctuation_uses_amount_aed(self, mocker):
        """Foreign sale amount_aed is authoritative for ops balance."""
        self._patch_ops_unpaid_queries(mocker, [(3, Decimal("3675.50"), 9)], Decimal("1000.50"), Decimal("0"))

        from services.ar_reconciliation_service import ARReconciliationService

        unpaid = ARReconciliationService._ops_unpaid(None, None, ("merchant",))
        assert unpaid == Decimal("2675.00")


class TestARBuildReport:
    """build_report — matched rows, missing GL account, aggregate totals."""

    @staticmethod
    def _patch_row(mocker, gl_bal, ops_bal, account=None):
        from models import GLAccount

        acc = account or MagicMock(id=99)
        acc_q = MagicMock()
        acc_q.filter_by.return_value = acc_q
        acc_q.first.return_value = acc
        mocker.patch.object(GLAccount, "query", new_callable=mocker.PropertyMock, return_value=acc_q)
        mocker.patch(
            "services.ar_reconciliation_service.scope_gl_accounts",
            side_effect=lambda q, **kw: q,
        )
        mocker.patch(
            "services.ar_reconciliation_service._get_receivable_concept_account",
            return_value="1130",
        )
        mocker.patch(
            "services.ar_reconciliation_service._get_partner_account",
            return_value="3350",
        )
        mocker.patch(
            "services.ar_reconciliation_service._get_merchant_account",
            return_value="2115",
        )
        mocker.patch(
            "services.ar_reconciliation_service.ARReconciliationService._gl_balance",
            return_value=Decimal(str(gl_bal)),
        )
        mocker.patch(
            "services.ar_reconciliation_service.ARReconciliationService._ops_unpaid",
            return_value=Decimal(str(ops_bal)),
        )
        # The workshop keeps its own AR (1134) and its own subledger query.
        mocker.patch(
            "services.ar_reconciliation_service._get_maintenance_account",
            return_value="1134",
        )
        mocker.patch(
            "services.ar_reconciliation_service.ARReconciliationService._ops_maintenance_unpaid",
            return_value=Decimal(str(ops_bal)),
        )

    def test_all_matched_within_tolerance(self, mocker, app):
        with app.app_context():
            self._patch_row(mocker, 5000, 5000)
            from services.ar_reconciliation_service import ARReconciliationService

            report = ARReconciliationService.build_report(tenant_id=1, branch_id=1)
        assert report["all_matched"] is True
        # Trade AR, partners, merchants and the maintenance workshop control.
        assert len(report["rows"]) == 4
        assert report["account_codes"]["receivable"] == "1130"
        assert report["account_codes"]["maintenance"] == "1134"

    def test_mismatch_flags_difference(self, mocker, app):
        with app.app_context():
            self._patch_row(mocker, 10000, 9500)
            from services.ar_reconciliation_service import ARReconciliationService

            report = ARReconciliationService.build_report(tenant_id=1)
        assert report["all_matched"] is False
        assert report["rows"][0]["matched"] is False
        assert report["rows"][0]["difference"] == 500.0

    def test_missing_gl_account_zero_balance(self, mocker, app):
        from models import GLAccount

        acc_q = MagicMock()
        acc_q.filter_by.return_value = acc_q
        acc_q.first.return_value = None
        with app.app_context():
            mocker.patch.object(GLAccount, "query", new_callable=mocker.PropertyMock, return_value=acc_q)
            mocker.patch(
                "services.ar_reconciliation_service.scope_gl_accounts",
                side_effect=lambda q, **kw: q,
            )
            mocker.patch(
                "services.ar_reconciliation_service.ARReconciliationService._ops_unpaid",
                return_value=Decimal("100"),
            )
            mocker.patch(
                "services.ar_reconciliation_service._get_receivable_concept_account",
                return_value="1130",
            )
            mocker.patch(
                "services.ar_reconciliation_service._get_partner_account",
                return_value="3350",
            )
            mocker.patch(
                "services.ar_reconciliation_service._get_merchant_account",
                return_value="2115",
            )
            from services.ar_reconciliation_service import ARReconciliationService

            report = ARReconciliationService.build_report(tenant_id=1)
        assert report["rows"][0]["gl_balance"] == 0.0
        assert report["total_ops"] == 300.0

    @pytest.mark.parametrize(
        "gl,ops,matched",
        [
            (1000, 1000, True),
            (1000, 999.99, True),
            (1000, 999.90, False),
        ],
    )
    def test_cent_tolerance_boundary(self, mocker, app, gl, ops, matched):
        with app.app_context():
            self._patch_row(mocker, gl, ops)
            from services.ar_reconciliation_service import ARReconciliationService

            report = ARReconciliationService.build_report(tenant_id=2)
        assert report["rows"][0]["matched"] is matched
