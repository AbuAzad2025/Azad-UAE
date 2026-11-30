"""Coverage boost for services/import_job_service.py.

Real branch tests for job creation/dedup/dry-run persistence, completion and
rollback guards, dataframe limits and encoding, import bookkeeping, and the
Celery skip/failure/retry/commit arcs. Patches stay at the service boundary;
DB-backed cases use the isolated test database through ``db_session``.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from models.product_import_job import ProductImportJob, ProductImportJobStatus
from services.import_job_service import (
    MAX_IMPORT_ROWS,
    MAX_XLSX_UNCOMPRESSED_BYTES,
    ImportJobService,
    NonRetryableImportError,
    ProductImportService,
    _job_artifacts,
    _job_upload_payload,
    _retries_exhausted,
    process_product_import_rollback_task,
    process_product_import_task,
)


@contextmanager
def _no_op_transaction(*_args, **_kwargs):
    yield


def _fake_self(*, retries=0, max_retries=3):
    fake = MagicMock()
    fake.request.id = "task-boost"
    fake.request.retries = retries
    fake.max_retries = max_retries
    fake.retry.side_effect = RuntimeError("retry requested")
    return fake


def _fake_app():
    app = MagicMock()
    ctx = MagicMock()
    ctx.__enter__.return_value = None
    ctx.__exit__.return_value = False
    app.app_context.return_value = ctx
    return app


def _configure_job(job_cls, job):
    query = job_cls.query.filter_by.return_value
    query.first_or_404.return_value = job
    query.filter_by.return_value.first_or_404.return_value = job


@pytest.fixture
def make_job(db_session, sample_tenant):
    def _make(**overrides):
        fields = dict(
            tenant_id=sample_tenant.id,
            user_id=None,
            job_name="Boost import",
            original_filename="products.csv",
            status=ProductImportJobStatus.PENDING,
            is_dry_run=False,
            summary={},
        )
        fields.update(overrides)
        job = ProductImportJob(**fields)
        db_session.add(job)
        db_session.flush()
        return job

    return _make


@pytest.fixture
def svc(sample_tenant):
    with patch("services.import_job_service.ProductService.get_default_warehouse", return_value=MagicMock(id=1)):
        return ProductImportService(sample_tenant.id)


# ── Job lifecycle helpers ────────────────────────────────────────────────


class TestCreateJob:
    def test_creates_pending_job_with_hash_and_name_fallback(self, db_session, sample_tenant):
        content = b"name,price\nWidget,10\n"
        job = ImportJobService.create_job(sample_tenant.id, None, content, "products.csv")
        db_session.flush()
        assert job.status == ProductImportJobStatus.PENDING
        assert job.job_name == "Import products.csv"
        assert job.file_size == len(content)
        assert job.file_hash == __import__("hashlib").sha256(content).hexdigest()
        assert job.is_dry_run is False

    def test_duplicate_completed_file_returns_existing_job(self, db_session, sample_tenant):
        content = b"name,price\nWidget,10\n"
        first = ImportJobService.create_job(sample_tenant.id, None, content, "products.csv")
        first.status = ProductImportJobStatus.COMPLETED
        db_session.flush()
        duplicate = ImportJobService.create_job(sample_tenant.id, None, content, "again.csv")
        assert duplicate.id == first.id

    def test_dry_run_persists_upload_payload_for_later_confirmation(self, db_session, sample_tenant, sample_user):
        content = b"name,price\nWidget,10\n"
        job = ImportJobService.create_job(
            sample_tenant.id, sample_user.id, content, "dry.csv", job_name="Preview", is_dry_run=True
        )
        db_session.flush()
        payload = job.summary["_upload_payload"]
        assert payload["filename"] == "dry.csv"
        assert base64.b64decode(payload["content_b64"]) == content
        assert job.job_name == "Preview"
        assert job.user_id == sample_user.id


class TestCompleteJob:
    def test_error_count_sets_completed_with_errors_and_keeps_private_keys(self, make_job, db_session):
        job = make_job(
            summary={
                "_upload_payload": {"content_b64": "eA==", "filename": "dry.csv"},
                "_rollback_artifacts": {"stock_movement_ids": [1]},
                "obsolete": "dropped",
            }
        )
        job.started_at = datetime.now(UTC)
        ImportJobService.complete_job(job.id, 1, 2, [10], [20], [{"row": 2}], [{"warn": 1}], {"total": 1})
        db_session.flush()
        assert job.status == ProductImportJobStatus.COMPLETED_WITH_ERRORS
        assert job.error_count == 2
        assert job.summary["total_errors"] == 2
        assert job.summary["_upload_payload"]["filename"] == "dry.csv"
        assert job.summary["_rollback_artifacts"]["stock_movement_ids"] == [1]
        assert "obsolete" not in job.summary
        assert job.summary["duration_seconds"] is not None

    def test_no_start_time_leaves_duration_none(self, make_job, db_session):
        job = make_job()
        ImportJobService.complete_job(job.id, 1, 0, [10], [], [], [], {})
        assert job.status == ProductImportJobStatus.COMPLETED
        assert job.summary["duration_seconds"] is None


class TestRollbackCreationGuard:
    def test_second_rollback_is_refused(self, make_job, db_session):
        original = make_job(status=ProductImportJobStatus.COMPLETED)
        existing = make_job(is_rollback=True, rollback_job_id=original.id)
        db_session.flush()
        with pytest.raises(ValueError, match="already has a rollback"):
            ImportJobService.create_rollback_job(original.id, None)
        assert existing.id is not None


class TestRollbackGuardErrors:
    def _job(self, **overrides):
        base = dict(
            is_rollback=False,
            status=ProductImportJobStatus.COMPLETED,
            tenant_id=11,
            created_product_ids=[101],
            updated_product_snapshots={},
            summary={"_rollback_artifacts": {"stock_movement_ids": [501], "gl_entry_ids": [301]}},
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_rollback_job_cannot_be_rolled_back(self):
        assert ImportJobService.rollback_guard_errors(self._job(is_rollback=True)) == [
            "A rollback job cannot itself be rolled back"
        ]

    def test_non_completed_status_is_refused(self):
        job = self._job(status=ProductImportJobStatus.PENDING)
        assert ImportJobService.rollback_guard_errors(job) == ["Can only rollback completed jobs"]

    def test_no_touched_products_is_safe(self):
        job = self._job(created_product_ids=[], updated_product_snapshots={})
        assert ImportJobService.rollback_guard_errors(job) == []

    def test_legacy_job_without_artifacts_is_refused(self):
        job = self._job(summary={})
        assert ImportJobService.rollback_guard_errors(job) == [
            "This job predates precise rollback tracking and cannot be rolled back safely"
        ]

    def test_clean_job_passes(self):
        job = self._job()
        with (
            patch("services.import_job_service.StockMovement") as movement,
            patch("services.import_job_service.GLJournalEntry") as entry,
            patch("models.SaleLine") as sale_line,
            patch("models.PurchaseLine") as purchase_line,
        ):
            movement.query.filter.return_value.all.return_value = []
            entry.query.filter.return_value.all.return_value = []
            sale_line.query.filter.return_value.count.return_value = 0
            purchase_line.query.filter.return_value.count.return_value = 0
            assert ImportJobService.rollback_guard_errors(job) == []

    def test_extra_movements_entries_and_document_lines_are_reported(self):
        job = self._job()
        extra_movement = SimpleNamespace(id=999)
        extra_entry = SimpleNamespace(id=888)
        with (
            patch("services.import_job_service.StockMovement") as movement,
            patch("services.import_job_service.GLJournalEntry") as entry,
            patch("models.SaleLine") as sale_line,
            patch("models.PurchaseLine") as purchase_line,
        ):
            movement.query.filter.return_value.all.return_value = [extra_movement]
            entry.query.filter.return_value.all.return_value = [extra_entry]
            sale_line.query.filter.return_value.count.return_value = 2
            purchase_line.query.filter.return_value.count.return_value = 1
            errors = ImportJobService.rollback_guard_errors(job)

        assert len(errors) == 3
        assert any("stock movement" in e for e in errors)
        assert any("GL entry" in e for e in errors)
        assert any("2 sale line(s) and 1 purchase line(s)" in e for e in errors)


# ── Dataframe / row validation ───────────────────────────────────────────


class TestDataframeGuards:
    def test_enforce_row_limit_raises_non_retryable(self):
        df = pd.DataFrame({"name": ["x"] * (MAX_IMPORT_ROWS + 1)})
        with pytest.raises(NonRetryableImportError, match="الحد الأقصى"):
            ProductImportService._enforce_row_limit(df)

    def test_process_dataframe_rejects_oversized_frame(self, svc):
        df = pd.DataFrame({"name": ["x"] * (MAX_IMPORT_ROWS + 1), "regular_price": [1] * (MAX_IMPORT_ROWS + 1)})
        results = svc.process_dataframe(df)
        assert results["rejected"] is True
        assert results["errors"] == 1
        assert results["summary"]["total_processed"] == 0
        assert results["errors_detail"][0]["row"] == MAX_IMPORT_ROWS + 1

    def test_progress_callback_fires_every_ten_rows(self, svc):
        df = pd.DataFrame({"name": [f"P{i}" for i in range(10)], "regular_price": [1] * 10})
        callback = MagicMock()
        with patch.object(svc, "_process_row", return_value=(True, {"id": 1, "action": "created"}, [])):
            svc.process_dataframe(df, progress_callback=callback)
        # The callback fires before row 10 is counted as a success.
        callback.assert_called_once_with(10, 9, 0)

    def test_zip_bomb_is_refused_before_read_excel(self, svc):
        archive = MagicMock()
        archive.__enter__.return_value.infolist.return_value = [
            SimpleNamespace(file_size=MAX_XLSX_UNCOMPRESSED_BYTES + 1)
        ]
        with (
            patch("zipfile.ZipFile", return_value=archive),
            pytest.raises(ValueError, match="غير المضغوط"),
        ):
            svc._read_dataframe(b"PK\x03\x04", "products.xlsx")

    def test_real_xlsx_is_read(self, svc):
        import io

        df = pd.DataFrame({"name": ["Widget"], "price": [10]})
        buffer = io.BytesIO()
        df.to_excel(buffer, index=False)
        parsed = svc._read_dataframe(buffer.getvalue(), "products.xlsx")
        assert list(parsed.columns) == ["name", "price"]
        assert parsed["name"].iloc[0] == "Widget"

    def test_validation_reports_warranty_and_missing_required(self, svc):
        missing = svc._validate_row(pd.Series({"name": None, "regular_price": None}), 2)
        assert any("Missing required field 'name'" in e for e in missing)
        assert any("Missing required field 'regular_price'" in e for e in missing)
        bad_warranty = svc._validate_row(pd.Series({"name": "X", "regular_price": 1, "warranty_days": "abc"}), 3)
        assert any("Invalid warranty days" in e for e in bad_warranty)

    def test_category_is_reused_or_created(self, svc):
        with patch(
            "services.import_job_service.ProductService.find_category_by_name",
            return_value=SimpleNamespace(id=42),
        ):
            assert svc._resolve_category("Existing") == 42
        with (
            patch("services.import_job_service.ProductService.find_category_by_name", return_value=None),
            patch(
                "services.import_job_service.ProductService.create_category",
                return_value=SimpleNamespace(id=43),
            ) as create,
        ):
            assert svc._resolve_category("  New  ") == 43
            create.assert_called_once_with(name="New", tenant_id=svc.tenant_id)

    def test_missing_sku_and_barcode_are_generated(self, svc):
        with patch("services.import_job_service.generate_sku", return_value="GEN-SKU"):
            assert svc._resolve_sku_barcode(pd.Series({"sku": None, "barcode": float("nan")})) == (
                "GEN-SKU",
                "GEN-SKU",
            )


class TestProcessRowArtifacts:
    def test_new_product_with_stock_records_artifacts(self, svc, db_session, make_job):
        job = make_job()
        from models import Product

        # create_product is patched but _process_row still adds the returned
        # object to the session, so it must be a mapped ORM instance.
        product = Product(
            tenant_id=svc.tenant_id,
            name="Widget",
            sku="SKU-777",
            regular_price=Decimal("10"),
        )
        db_session.add(product)
        db_session.flush()
        movement = SimpleNamespace(id=555)
        row = pd.Series(
            {
                "name": "Widget",
                "regular_price": "10",
                "cost_price": "5",
                "current_stock": 3,
                "warranty_days": 0,
                "part_number": "",
                "unit": "pcs",
                "sku": "SKU-777",
                "barcode": "BC-777",
                "category": None,
            }
        )
        with (
            patch("services.import_job_service.ProductService.find_duplicate_product", return_value=None),
            patch("services.import_job_service.ProductService.create_product", return_value=product),
            patch("services.import_job_service.ProductService.find_category_by_name", return_value=None),
            patch("services.import_job_service.ProductService.create_category"),
            patch("services.import_job_service.StockService.add_opening_stock", return_value=movement) as add_stock,
            patch("services.import_job_service.GLJournalEntry") as gl,
            patch("services.import_job_service.ProductWarehouseStock") as wh_stock,
        ):
            gl.query.filter.return_value.all.side_effect = [[], [SimpleNamespace(id=801)]]
            wh_stock.query.filter_by.return_value.first.return_value = SimpleNamespace(id=901)
            ok, data, errors = svc._process_row(row, 2, job=job)

        assert ok is True and errors == []
        assert data["action"] == "created"
        add_stock.assert_called_once()
        artifacts = job.summary["_rollback_artifacts"]
        assert artifacts["stock_movement_ids"] == [555]
        assert artifacts["gl_entry_ids"] == [801]
        assert artifacts["warehouse_stock_ids"] == [901]


class TestRunImportRejection:
    def test_rejected_results_fail_the_job_and_raise(self, svc, make_job):
        job = make_job()
        rejected = {"rejected": True, "error": "الملف يتجاوز الحد الأقصى"}
        with (
            patch.object(svc, "_read_dataframe", return_value=pd.DataFrame({"name": ["x"]})),
            patch.object(svc, "process_dataframe", return_value=rejected),
            pytest.raises(ValueError, match="الحد الأقصى"),
        ):
            svc.run_import(b"bytes", "products.csv", job=job)
        assert job.status == ProductImportJobStatus.FAILED


# ── Celery task arcs ─────────────────────────────────────────────────────


class TestRetryHelper:
    @pytest.mark.parametrize(
        "retries,max_retries,expected",
        [(0, 3, False), (3, 3, True), (4, 3, True), (0, -1, False)],
    )
    def test_retries_exhausted(self, retries, max_retries, expected):
        task = SimpleNamespace(request=SimpleNamespace(retries=retries), max_retries=max_retries)
        assert _retries_exhausted(task) is expected

    def test_unparseable_retry_metadata_is_not_exhausted(self):
        task = SimpleNamespace(request=SimpleNamespace(retries="oops"), max_retries=3)
        assert _retries_exhausted(task) is False


class TestCeleryNonRetryableFailure:
    def test_row_limit_failure_is_terminal_without_retry(self):
        fake = _fake_self()
        job = MagicMock()
        job.id = 12
        job.tenant_id = 11
        job.template_id = None
        _configure_job(MagicMock(), job)
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction", _no_op_transaction),
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ProductImportService") as svc_cls,
            patch("services.import_job_service.ImportJobService.fail_job") as fail_job,
        ):
            _configure_job(job_cls, job)
            svc_cls.return_value.run_import.side_effect = NonRetryableImportError("too many rows")
            output = process_product_import_task.run.__func__(fake, 12, base64.b64encode(b"x").decode(), "products.csv")

        assert output == {"status": "failed", "error": "too many rows", "retryable": False}
        fail_job.assert_called_once_with(12, "too many rows")
        fake.retry.assert_not_called()


class TestFailureRecordingNeverMasksTheReason:
    """A broken audit write must not replace the failure or stop a retry."""

    @staticmethod
    def _job(job_id):
        job = MagicMock()
        job.id = job_id
        job.tenant_id = 11
        job.template_id = None
        return job

    def test_nonretryable_record_error_keeps_reason_and_no_retry(self):
        fake = _fake_self()
        job = self._job(12)
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction", _no_op_transaction),
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ProductImportService") as svc_cls,
            patch(
                "services.import_job_service.ImportJobService.fail_job",
                side_effect=RuntimeError("audit down"),
            ),
        ):
            _configure_job(job_cls, job)
            svc_cls.return_value.run_import.side_effect = NonRetryableImportError("too many rows")
            output = process_product_import_task.run.__func__(fake, 12, base64.b64encode(b"x").decode(), "products.csv")

        assert output == {"status": "failed", "error": "too many rows", "retryable": False}
        fake.retry.assert_not_called()

    def test_retry_is_still_requested_when_audit_write_fails(self):
        fake = _fake_self()
        job = self._job(13)
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction", _no_op_transaction),
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ProductImportService") as svc_cls,
            patch(
                "services.import_job_service.ImportJobService.record_retry_failure",
                side_effect=RuntimeError("audit down"),
            ),
            pytest.raises(RuntimeError, match="retry requested"),
        ):
            _configure_job(job_cls, job)
            svc_cls.return_value.run_import.side_effect = RuntimeError("boom")
            process_product_import_task.run.__func__(fake, 13, base64.b64encode(b"x").decode(), "products.csv")

        fake.retry.assert_called_once()
        assert str(fake.retry.call_args.kwargs["exc"]) == "boom"

    def test_rollback_record_error_keeps_original_reason(self):
        rollback_job = MagicMock()
        rollback_job.id = 46
        rollback_job.status = ProductImportJobStatus.PENDING

        def boundary(name, *_args, **_kwargs):
            if name == "import_rollback":
                raise RuntimeError("delete boom")
            return _no_op_transaction()

        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction", side_effect=boundary),
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("models.product_import_job.ProductImportRollbackLog"),
            patch("services.import_job_service.ImportJobService.fail_job", side_effect=RuntimeError("audit down")),
            pytest.raises(NonRetryableImportError, match="delete boom"),
        ):
            query = job_cls.query.filter_by.return_value
            query.first_or_404.return_value = rollback_job
            query.first.return_value = rollback_job
            process_product_import_rollback_task.run(46)


class TestRollbackTaskBranches:
    def test_already_rolled_back_is_a_no_op(self):
        job = MagicMock()
        job.status = ProductImportJobStatus.ROLLED_BACK
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction") as boundary,
            patch("services.import_job_service.ProductImportJob") as job_cls,
        ):
            job_cls.query.filter_by.return_value.first_or_404.return_value = job
            assert process_product_import_rollback_task.run(44) == {"status": "already_rolled_back"}
        boundary.assert_not_called()

    def test_guard_errors_are_refused(self):
        rollback_job = MagicMock()
        rollback_job.id = 45
        rollback_job.tenant_id = 11
        rollback_job.rollback_job_id = 5
        rollback_job.status = ProductImportJobStatus.PENDING
        original = MagicMock()
        original.id = 5
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction", _no_op_transaction),
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("models.product_import_job.ProductImportRollbackLog") as log_cls,
            patch(
                "services.import_job_service.ImportJobService.rollback_guard_errors",
                return_value=["rollback refused"],
            ),
            pytest.raises(NonRetryableImportError, match="rollback refused"),
        ):
            query = job_cls.query.filter_by.return_value
            query.first_or_404.return_value = rollback_job
            query.first.return_value = original
            log_cls.query.filter_by.return_value.first.return_value = None
            process_product_import_rollback_task.run(45)

    def test_rollback_failure_marks_job_failed(self):
        rollback_job = MagicMock()
        rollback_job.id = 46
        rollback_job.status = ProductImportJobStatus.PENDING

        def boundary(name, *_args, **_kwargs):
            if name == "import_rollback":
                raise RuntimeError("delete boom")
            return nullcontext()

        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction", side_effect=boundary),
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ImportJobService.fail_job") as fail_job,
            pytest.raises(NonRetryableImportError, match="delete boom"),
        ):
            job_cls.query.filter_by.return_value.first_or_404.return_value = rollback_job
            job_cls.query.filter_by.return_value.first.return_value = rollback_job
            process_product_import_rollback_task.run(46)
        fail_job.assert_called_once_with(46, "delete boom")


# ── Remaining private-helper / branch paths ──────────────────────────────


class TestPrivateSummaryHelpers:
    def test_job_artifacts_reuses_and_normalizes_existing_dict(self, make_job):
        job = make_job(
            summary={
                "_rollback_artifacts": {
                    "stock_movement_ids": "not-a-list",
                    "gl_entry_ids": [1],
                    # warehouse_stock_ids deliberately absent
                }
            }
        )
        artifacts = _job_artifacts(job)
        assert artifacts is job.summary["_rollback_artifacts"]
        assert artifacts["stock_movement_ids"] == []
        assert artifacts["gl_entry_ids"] == [1]
        assert artifacts["warehouse_stock_ids"] == []

    def test_upload_payload_returns_dict_only(self):
        from services.import_job_service import _UPLOAD_PAYLOAD_KEY

        assert _job_upload_payload(SimpleNamespace(summary={_UPLOAD_PAYLOAD_KEY: {"filename": "x"}})) == {
            "filename": "x"
        }
        assert _job_upload_payload(SimpleNamespace(summary={_UPLOAD_PAYLOAD_KEY: "not-a-dict"})) is None
        assert _job_upload_payload(SimpleNamespace(summary=None)) is None

    def test_record_retry_failure_without_tenant_scope(self, make_job, db_session):
        job = make_job()
        ImportJobService.record_retry_failure(job.id, "boom")
        db_session.flush()
        assert job.summary["_celery_retry_pending"] is True
        assert job.status == ProductImportJobStatus.PENDING


class TestDataframeReaderFallbacks:
    def test_non_zip_xlsx_falls_through_to_read_excel(self, svc):
        expected = pd.DataFrame({"name": ["Widget"]})
        with patch("services.import_job_service.pd.read_excel", return_value=expected) as read:
            df = svc._read_dataframe(b"definitely not a zip", "products.xlsx")
        assert df is expected
        read.assert_called_once()


class TestProcessRowRemainingBranches:
    def _product(self, svc, db_session):
        from models import Product

        product = Product(
            tenant_id=svc.tenant_id,
            name="Widget",
            sku="SKU-BOOST",
            regular_price=Decimal("10"),
        )
        db_session.add(product)
        db_session.flush()
        return product

    def test_validation_errors_are_returned_without_writing(self, svc, db_session):
        row = pd.Series({"name": None, "regular_price": None})
        ok, data, errors = svc._process_row(row, 2)
        assert ok is False and data is None and errors

    def test_duplicate_is_refused_when_update_is_off(self, svc, db_session, sample_product):
        row = pd.Series(
            {
                "name": "Other",
                "regular_price": "10",
                "sku": sample_product.sku,
                "barcode": sample_product.barcode,
            }
        )
        with patch(
            "services.import_job_service.ProductService.find_duplicate_product",
            return_value=sample_product,
        ):
            ok, _data, errors = svc._process_row(row, 2, update_existing=False)
        assert ok is False
        assert any("Duplicate SKU/Barcode" in e for e in errors)

    def test_zero_stock_skips_the_stock_branch(self, svc, db_session):
        product = self._product(svc, db_session)
        row = pd.Series(
            {
                "name": "Widget",
                "regular_price": "10",
                "sku": product.sku,
                "barcode": product.barcode,
                "current_stock": 0,
            }
        )
        with (
            patch("services.import_job_service.ProductService.find_duplicate_product", return_value=None),
            patch("services.import_job_service.ProductService.create_product", return_value=product),
            patch("services.import_job_service.StockService.add_opening_stock") as add_stock,
        ):
            ok, _data, errors = svc._process_row(row, 2)
        assert ok is True and errors == []
        add_stock.assert_not_called()

    def test_stock_without_job_does_not_record_artifacts(self, svc, db_session):
        product = self._product(svc, db_session)
        row = pd.Series(
            {
                "name": "Widget",
                "regular_price": "10",
                "sku": product.sku,
                "barcode": product.barcode,
                "current_stock": 2,
            }
        )
        with (
            patch("services.import_job_service.ProductService.find_duplicate_product", return_value=None),
            patch("services.import_job_service.ProductService.create_product", return_value=product),
            patch("services.import_job_service.StockService.add_opening_stock", return_value=MagicMock(id=1)),
        ):
            ok, _data, errors = svc._process_row(row, 2, job=None)
        assert ok is True and errors == []

    def test_no_movement_no_warehouse_and_no_warehouse_stock(self, make_job, db_session, sample_tenant):
        with patch("services.import_job_service.ProductService.get_default_warehouse", return_value=None):
            no_warehouse = ProductImportService(sample_tenant.id)
        product = self._product(no_warehouse, db_session)
        row = pd.Series(
            {
                "name": "Widget",
                "regular_price": "10",
                "sku": product.sku,
                "barcode": product.barcode,
                "current_stock": 2,
            }
        )
        job = make_job()
        with (
            patch("services.import_job_service.ProductService.find_duplicate_product", return_value=None),
            patch("services.import_job_service.ProductService.create_product", return_value=product),
            patch("services.import_job_service.StockService.add_opening_stock", return_value=None),
            patch("services.import_job_service.GLJournalEntry") as gl,
        ):
            gl.query.filter.return_value.all.return_value = []
            ok, _data, errors = no_warehouse._process_row(row, 2, job=job)
        assert ok is True and errors == []
        assert _job_artifacts(job)["stock_movement_ids"] == []
        assert _job_artifacts(job)["gl_entry_ids"] == []
        assert _job_artifacts(job)["warehouse_stock_ids"] == []

    def test_warehouse_stock_missing_is_tolerated(self, svc, db_session, make_job):
        product = self._product(svc, db_session)
        row = pd.Series(
            {
                "name": "Widget",
                "regular_price": "10",
                "sku": product.sku,
                "barcode": product.barcode,
                "current_stock": 2,
            }
        )
        job = make_job()
        with (
            patch("services.import_job_service.ProductService.find_duplicate_product", return_value=None),
            patch("services.import_job_service.ProductService.create_product", return_value=product),
            patch("services.import_job_service.StockService.add_opening_stock", return_value=MagicMock(id=3)),
            patch("services.import_job_service.GLJournalEntry") as gl,
            patch("services.import_job_service.ProductWarehouseStock") as wh_stock,
        ):
            gl.query.filter.return_value.all.return_value = []
            wh_stock.query.filter_by.return_value.first.return_value = None
            ok, _data, errors = svc._process_row(row, 2, job=job)
        assert ok is True and errors == []
        assert _job_artifacts(job)["warehouse_stock_ids"] == []


class TestProcessDataframeRemainingBranches:
    def test_dry_run_valid_row_counts_as_success(self, svc):
        df = pd.DataFrame({"name": ["Widget"], "regular_price": [10]})
        results = svc.process_dataframe(df, dry_run=True)
        assert results["success"] == 1
        assert results["errors"] == 0
        assert results["created_ids"] == []

    def test_row_errors_are_counted(self, svc):
        df = pd.DataFrame({"name": ["Bad"], "regular_price": [10]})
        with patch.object(svc, "_process_row", return_value=(False, None, ["Row 2: bad"])):
            results = svc.process_dataframe(df)
        assert results["success"] == 0
        assert results["errors"] == 1
        assert results["errors_detail"][0]["error"] == "Row 2: bad"


class TestRunImportProgressReporting:
    def test_progress_reaches_both_job_and_celery_reporter(self, svc, make_job):
        job = make_job()
        df = pd.DataFrame({"name": [f"P{i}" for i in range(10)], "regular_price": [1] * 10})
        reporter = MagicMock()
        svc._celery_state_callback = reporter
        results = {
            "success": 10,
            "errors": 0,
            "errors_detail": [],
            "warnings": [],
            "created_ids": list(range(10)),
            "updated_ids": [],
            "summary": {"total_processed": 10, "created": 10, "updated": 0, "errors": 0},
        }

        def process(df, **kwargs):
            callback = kwargs.get("progress_callback")
            if callback is not None:
                callback(10, 9, 0)
            return results

        with (
            patch.object(svc, "_read_dataframe", return_value=df),
            patch.object(svc, "process_dataframe", side_effect=process),
        ):
            svc.run_import(b"bytes", "products.csv", job=job)
        reporter.assert_called_once_with(10, 9, 0)
        assert job.processed_rows == 10

    def test_completed_job_is_skipped_with_finished_reason(self):
        fake = _fake_self()
        job = MagicMock()
        job.id = 13
        job.tenant_id = 11
        job.template_id = None
        job.status = ProductImportJobStatus.COMPLETED
        job.summary = {}
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction") as boundary,
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ProductImportService") as svc_cls,
        ):
            _configure_job(job_cls, job)
            output = process_product_import_task.run.__func__(fake, 13, base64.b64encode(b"x").decode(), "products.csv")
        assert output == {"status": "skipped", "reason": "job already finished"}
        svc_cls.assert_not_called()
        boundary.assert_not_called()
