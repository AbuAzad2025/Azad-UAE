"""Coverage for the remaining uncovered branches of ``routes/purchases.py``.

Targets the index status/search filters, the purchase-return form parser
(malformed line ids, unknown lines, malformed quantities), the JSON quantity
filter, and the branch-scope guard on the procurement routes. Services are
mocked at the route boundary; the Flask request parsing and the permission
guards stay real.
"""

from __future__ import annotations

from contextlib import ExitStack
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.routes.conftest import _chain_query


@pytest.fixture
def p2_client(app_factory, bypass_permission_auth):
    from routes.purchases import purchases_bp

    return app_factory(purchases_bp).test_client()


def _purchase():
    line = MagicMock()
    line.id = 11
    line.product_id = 5
    line.unit_cost = Decimal("10")
    purchase = MagicMock()
    purchase.id = 5
    purchase.tenant_id = 1
    purchase.branch_id = None
    purchase.status = "confirmed"
    purchase.lines = [line]
    return purchase


class TestIndexFilters:
    def _index(self, stack):
        stack.enter_context(patch("routes.purchases.tenant_query", _chain_query(all=[])))
        stack.enter_context(patch("routes.purchases.should_show_all_branch_columns", return_value=False))
        return stack.enter_context(patch("routes.purchases.render_template", return_value="ok"))

    def test_unknown_status_falls_back_to_confirmed(self, p2_client):
        with ExitStack() as stack:
            render = self._index(stack)
            resp = p2_client.get("/purchases/", query_string={"status": "not-a-status"})
        assert resp.status_code == 200
        assert render.call_args.kwargs["status_filter"] == "confirmed"

    def test_all_status_skips_the_status_filter(self, p2_client):
        with ExitStack() as stack:
            render = self._index(stack)
            resp = p2_client.get("/purchases/", query_string={"status": "all", "search": "PU-2026"})
        assert resp.status_code == 200
        assert render.call_args.kwargs["status_filter"] == "all"
        assert render.call_args.kwargs["search"] == "PU-2026"


class TestPurchaseReturnFormParsing:
    def _return_env(self, stack, purchase=None):
        stack.enter_context(patch("routes.purchases.tenant_get_or_404", return_value=purchase or _purchase()))
        stack.enter_context(patch("routes.purchases.atomic_transaction"))
        stack.enter_context(patch("routes.purchases.render_template", return_value="ok"))
        return stack.enter_context(
            patch(
                "services.purchase_service.PurchaseService.create_purchase_return",
                return_value=MagicMock(return_number="PR-1"),
            )
        )

    def test_malformed_line_ids_and_quantities_are_skipped(self, p2_client):
        with ExitStack() as stack:
            create = self._return_env(stack)
            resp = p2_client.post(
                "/purchases/5/return",
                data={
                    "line_ids": ["not-an-int", "999", "11"],
                    "return_qty_11": "not-a-number",
                    "reason": "damaged",
                },
                follow_redirects=False,
            )
        assert resp.status_code == 302
        create.assert_not_called()

    def test_valid_form_line_reaches_the_service(self, p2_client):
        with ExitStack() as stack:
            create = self._return_env(stack)
            resp = p2_client.post(
                "/purchases/5/return",
                data={"line_ids": ["11"], "return_qty_11": "2", "reason": "damaged"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        create.assert_called_once()
        lines = create.call_args.args[2]
        assert lines[0]["purchase_line_id"] == 11
        assert lines[0]["quantity"] == Decimal("2")
        assert lines[0]["unit_cost"] == Decimal("10")

    def test_draft_purchase_cannot_be_returned(self, p2_client):
        purchase = _purchase()
        purchase.status = "draft"
        with ExitStack() as stack:
            create = self._return_env(stack, purchase=purchase)
            resp = p2_client.post(
                "/purchases/5/return",
                data={"line_ids": ["11"], "return_qty_11": "2"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        create.assert_not_called()


class TestJsonReturnQuantityFilter:
    def test_malformed_json_quantity_is_dropped(self, p2_client):
        with ExitStack() as stack:
            create = self._return_env_for_json(stack)
            resp = p2_client.post(
                "/purchases/5/return",
                json={"lines": [{"purchase_line_id": 11, "quantity": "not-a-number"}]},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        create.assert_not_called()

    def test_positive_json_quantity_is_kept(self, p2_client):
        with ExitStack() as stack:
            create = self._return_env_for_json(stack)
            resp = p2_client.post(
                "/purchases/5/return",
                json={"lines": [{"purchase_line_id": 11, "quantity": 2}]},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        create.assert_called_once()
        assert create.call_args.args[2][0]["quantity"] == 2

    def _return_env_for_json(self, stack):
        stack.enter_context(patch("routes.purchases.tenant_get_or_404", return_value=_purchase()))
        stack.enter_context(patch("routes.purchases.atomic_transaction"))
        stack.enter_context(patch("routes.purchases.render_template", return_value="ok"))
        return stack.enter_context(
            patch(
                "services.purchase_service.PurchaseService.create_purchase_return",
                return_value=MagicMock(return_number="PR-2"),
            )
        )


class TestProcurementBranchScope:
    def _scope_env(self, stack, branch_id):
        record = MagicMock()
        record.branch_id = branch_id
        stack.enter_context(patch("routes.purchases.tenant_get_or_404", return_value=record))
        stack.enter_context(patch("utils.decorators.branch_scope_id", return_value=2))
        stack.enter_context(patch("routes.purchases.render_template", return_value="denied"))
        submit = stack.enter_context(patch("services.procurement_service.ProcurementService.submit_requisition"))
        return submit

    @pytest.mark.parametrize("branch_id", ["not-an-int", "9"])
    def test_a_record_outside_the_branch_is_403(self, p2_client, branch_id):
        with ExitStack() as stack:
            submit = self._scope_env(stack, branch_id)
            resp = p2_client.post("/purchases/requisitions/1/submit", follow_redirects=False)
        assert resp.status_code == 403
        submit.assert_not_called()

    def test_a_record_in_scope_reaches_the_service(self, p2_client):
        with ExitStack() as stack:
            submit = self._scope_env(stack, "2")
            resp = p2_client.post("/purchases/requisitions/1/submit", follow_redirects=False)
        assert resp.status_code == 302
        submit.assert_called_once()

    @pytest.mark.parametrize(
        ("url", "service"),
        [
            ("/purchases/requisitions/1/approve", "approve_requisition"),
            ("/purchases/requisitions/1/reject", "reject_requisition"),
            ("/purchases/grn/1/confirm", "confirm_grn"),
        ],
    )
    def test_other_procurement_routes_deny_an_out_of_branch_record(self, p2_client, url, service):
        record = MagicMock()
        record.branch_id = "outside"
        with (
            patch("routes.purchases.tenant_get_or_404", return_value=record),
            patch("utils.decorators.branch_scope_id", return_value=2),
            patch("routes.purchases.render_template", return_value="denied"),
            patch(f"services.procurement_service.ProcurementService.{service}") as operation,
        ):
            resp = p2_client.post(url, follow_redirects=False)
        assert resp.status_code == 403
        operation.assert_not_called()

    def test_reject_value_error_is_flashed_and_redirected(self, p2_client):
        record = MagicMock()
        record.branch_id = None
        with (
            patch("routes.purchases.tenant_get_or_404", return_value=record),
            patch("routes.purchases.atomic_transaction"),
            patch(
                "services.procurement_service.ProcurementService.reject_requisition",
                side_effect=ValueError("already rejected"),
            ),
        ):
            resp = p2_client.post(
                "/purchases/requisitions/1/reject", data={"reason": "duplicate"}, follow_redirects=False
            )
        assert resp.status_code == 302
