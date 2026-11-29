"""Focused coverage for routes/sales.py uncovered branches.

Targets: create() re-raising an HTTPException (301), get-price warehouse
access refusal (768-769), archived() branch/seller skips (808, 810),
archive() seller ban (907-910) and restore() scope denials including the
live-row-gone snapshot path (953-962). The calculate-totals API is exercised
on its invalid-input paths as well.

The shared ``_patches`` context manager and mock builders come from the
existing sales coverage suite so the route boundary is prepared identically.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from werkzeug.exceptions import Forbidden

from tests.unit.routes.test_sales_cov3 import _patches


@pytest.fixture
def client(app_factory, bypass_permission_auth):
    from routes.sales import sales_bp

    return app_factory(sales_bp).test_client()


def _archived_record(record_id=1, data=None):
    record = MagicMock()
    record.record_id = record_id
    record.data = (
        data
        if data is not None
        else {
            "sale_number": "S-1",
            "sale_date": "2026-06-26T00:00:00Z",
            "total_amount": 100,
            "currency": "AED",
            "payment_status": "unpaid",
            "branch_id": 2,
        }
    )
    record.archived_at = "2026-06-27T00:00:00Z"
    return record


class TestCreateHttpExceptionPropagates:
    def test_scoped_lookup_forbidden_is_not_swallowed(self, client):
        with (
            _patches(),
            patch("routes.sales.tenant_get_or_404", side_effect=Forbidden()),
        ):
            resp = client.post(
                "/sales/create",
                data={
                    "customer_id": "5",
                    "line_count": "1",
                    "lines[0][product_id]": "10",
                    "lines[0][quantity]": "1",
                },
            )
        assert resp.status_code == 403


class TestGetPriceWarehouseAccess:
    def test_access_refusal_returns_403(self, client):
        with (
            _patches(),
            patch("routes.sales.ensure_warehouse_access", side_effect=ValueError("warehouse out of scope")),
        ):
            resp = client.get("/sales/api/get-price?product_id=10&customer_id=5&warehouse_id=9")
        assert resp.status_code == 403
        assert resp.get_json()["success"] is False
        assert "warehouse out of scope" in resp.get_json()["message"]


class TestArchivedVisibilitySkips:
    def test_branch_scoped_sale_is_skipped(self, client, mocker):
        mocker.patch(
            "services.sale_service.SaleService.list_archived_sale_records",
            return_value=[_archived_record()],
        )
        with (
            _patches(branch_scope=3),
            patch("routes.sales.render_template", return_value="ok") as rendered,
        ):
            resp = client.get("/sales/archived")

        assert resp.status_code == 200
        assert rendered.call_args.kwargs["sales"] == []

    def test_other_sellers_sale_is_skipped(self, client, bypass_permission_auth, mocker):
        bypass_permission_auth.is_seller.return_value = True
        bypass_permission_auth.id = 99
        mocker.patch(
            "services.sale_service.SaleService.list_archived_sale_records",
            return_value=[_archived_record()],
        )
        with (
            _patches(),
            patch("routes.sales.render_template", return_value="ok") as rendered,
        ):
            resp = client.get("/sales/archived")

        assert resp.status_code == 200
        assert rendered.call_args.kwargs["sales"] == []


class TestArchiveSellerBan:
    def test_seller_cannot_archive(self, client, bypass_permission_auth, mocker):
        bypass_permission_auth.is_seller.return_value = True
        archive_record = mocker.patch("services.archive_service.ArchiveService.archive_record")

        with _patches():
            resp = client.post("/sales/1/archive")

        assert resp.status_code == 302
        assert "/sales/" in resp.headers["Location"]
        archive_record.assert_not_called()


class TestRestoreScopeDenials:
    def test_out_of_scope_live_sale_is_refused(self, client, mocker):
        mocker.patch(
            "services.sale_service.SaleService.get_archived_sale_record",
            return_value=_archived_record(),
        )
        delete = mocker.patch("routes.sales.db.session.delete")

        with _patches(branch_scope=3):
            resp = client.post("/sales/1/restore")

        assert resp.status_code == 403
        delete.assert_not_called()

    def test_gone_live_row_snapshot_branch_mismatch_is_refused(self, client, mocker):
        mocker.patch(
            "services.sale_service.SaleService.get_archived_sale_record",
            return_value=_archived_record(data={"branch_id": 2}),
        )
        with (
            _patches(branch_scope=3),
            patch("routes.sales.tenant_get", return_value=None),
        ):
            resp = client.post("/sales/1/restore")

        assert resp.status_code == 403

    def test_gone_live_row_seller_is_refused(self, client, bypass_permission_auth, mocker):
        bypass_permission_auth.is_seller.return_value = True
        mocker.patch(
            "services.sale_service.SaleService.get_archived_sale_record",
            return_value=_archived_record(data={"branch_id": 2}),
        )
        delete = mocker.patch("routes.sales.db.session.delete")

        with (
            _patches(),
            patch("routes.sales.tenant_get", return_value=None),
        ):
            resp = client.post("/sales/1/restore")

        assert resp.status_code == 403
        delete.assert_not_called()


class TestCalculateTotalsInvalidInput:
    def test_invalid_money_field_returns_400(self, client):
        with _patches():
            resp = client.post(
                "/sales/api/calculate-totals",
                json={"lines": [], "discount_amount": "not-a-number"},
            )
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    def test_invalid_lines_are_skipped_but_positive_count_kept(self, client):
        with _patches():
            resp = client.post(
                "/sales/api/calculate-totals",
                json={
                    "lines": [
                        {"product_id": 10, "quantity": "bad", "unit_price": "also-bad"},
                        {"product_id": 10, "quantity": 2, "unit_price": 10},
                    ]
                },
            )
        assert resp.status_code == 200
        data = resp.get_json()["data"]
        assert data["line_count"] == 1
        assert data["subtotal"] == 20.0
