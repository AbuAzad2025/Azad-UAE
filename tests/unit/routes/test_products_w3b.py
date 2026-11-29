"""Wave 3B: sync-import rollback boundary and per-row grid savepoints."""

from __future__ import annotations

import tempfile
import uuid
from contextlib import contextmanager
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def upload_dir():
    path = tempfile.mkdtemp()
    yield path


@pytest.fixture
def products_w3b_client(app_factory, bypass_permission_auth, upload_dir):
    from routes.products import products_bp

    app = app_factory(products_bp, config_overrides={"UPLOAD_FOLDER": upload_dir})
    return app.test_client()


class TestSyncImportFailure:
    def test_failure_rolls_back_before_recording_job_failure(self, products_w3b_client):
        events: list[tuple[str, str]] = []

        @contextmanager
        def recording_boundary(description):
            events.append((description, "enter"))
            try:
                yield
            except Exception:
                events.append((description, "rollback"))
                raise
            else:
                events.append((description, "commit"))

        job = MagicMock()
        job.id = 17
        with (
            patch("services.import_job_service.ImportJobService.create_job", return_value=job),
            patch(
                "services.import_job_service.ProductImportService.run_import",
                side_effect=RuntimeError("bad file"),
            ),
            patch("routes.products.ImportJobService.fail_job") as fail_job,
            patch("routes.products.atomic_transaction", recording_boundary),
            patch("routes.products.flash"),
        ):
            resp = products_w3b_client.post(
                "/products/import",
                data={"file": (BytesIO(b"x"), "products.xlsx")},
                content_type="multipart/form-data",
            )

        assert resp.status_code == 302
        assert resp.location.endswith("/products/import")
        fail_job.assert_called_once_with(job.id, "bad file")
        assert ("product_import_sync", "rollback") in events
        assert ("import_sync_fail", "commit") in events
        assert events.index(("product_import_sync", "rollback")) < events.index(("import_sync_fail", "enter"))

    def test_success_commits_the_import_boundary(self, products_w3b_client):
        events: list[tuple[str, str]] = []

        @contextmanager
        def recording_boundary(description):
            events.append((description, "enter"))
            try:
                yield
            except Exception:
                events.append((description, "rollback"))
                raise
            else:
                events.append((description, "commit"))

        job = MagicMock()
        job.id = 18
        results = {"dry_run": False, "success": 2, "errors": 0}
        with (
            patch("services.import_job_service.ImportJobService.create_job", return_value=job),
            patch("services.import_job_service.ProductImportService.run_import", return_value=results),
            patch("routes.products.ImportJobService.fail_job") as fail_job,
            patch("routes.products.atomic_transaction", recording_boundary),
            patch("routes.products.flash"),
        ):
            resp = products_w3b_client.post(
                "/products/import",
                data={"file": (BytesIO(b"x"), "products.xlsx")},
                content_type="multipart/form-data",
            )

        assert resp.status_code == 302
        assert resp.location.endswith("/products/import/jobs/18")
        fail_job.assert_not_called()
        assert ("product_import_sync", "commit") in events
        assert ("import_sync_fail", "enter") not in events


class TestGridRowIsolation:
    def test_failing_stock_row_does_not_leave_a_zero_stock_product(
        self, products_w3b_client, db_session, sample_tenant
    ):
        from models import Product

        unique = uuid.uuid4().hex[:8]
        good_name, bad_name = f"W3B-Good-{unique}", f"W3B-Broken-{unique}"
        good_sku, bad_sku = f"W3B-G-{unique}", f"W3B-B-{unique}"
        stock_calls: list[int] = []

        def fake_stock(*, product_id, quantity, notes, warehouse_id):
            stock_calls.append(product_id)
            if len(stock_calls) == 2:
                # Simulates a GL posting failure after the product was flushed.
                raise RuntimeError("stock posting failed")
            return MagicMock()

        payload = {
            "name[]": [good_name, bad_name],
            "price[]": ["10", "20"],
            "cost[]": ["5", "8"],
            "stock[]": ["2", "3"],
            "sku[]": [good_sku, bad_sku],
            "barcode[]": [good_sku, bad_sku],
        }
        try:
            # The auth fixture's mock user belongs to tenant 1; point the real
            # ORM write guard at this test's tenant so the inserts are honest.
            with (
                patch("utils.tenant_orm._active_tenant_for_orm", return_value=sample_tenant.id),
                patch("routes.products.get_active_tenant_id", return_value=sample_tenant.id),
                patch(
                    "routes.products.ProductService.get_default_warehouse",
                    return_value=MagicMock(id=None),
                ),
                patch("routes.products.StockService.add_opening_stock", side_effect=fake_stock),
            ):
                resp = products_w3b_client.post("/products/import-grid", data=payload)

            assert resp.status_code == 302
            assert len(stock_calls) == 2
            persisted = (
                db_session.query(Product)
                .filter(
                    Product.tenant_id == sample_tenant.id,
                    Product.name.in_([good_name, bad_name]),
                )
                .all()
            )
            assert [product.name for product in persisted] == [good_name]
        finally:
            from utils.tenanting import without_tenant_scope

            with without_tenant_scope():
                db_session.query(Product).filter(
                    Product.tenant_id == sample_tenant.id,
                    Product.name.in_([good_name, bad_name]),
                ).delete(synchronize_session=False)
                db_session.commit()
