"""Wave 3B: import-job failure history and Celery skip/retry semantics.

The defects pinned here are the ones that made a FAILED job re-import on a
redelivered message, and overwrote the error of the previous attempt with the
error of the next one. Boundaries are mocked in the task tests (the task owns
its own app context) and real in the helper tests (db_session).
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from models.product_import_job import ProductImportJob, ProductImportJobStatus
from services.import_job_service import (
    _RETRY_EXHAUSTED_KEY,
    _RETRY_PENDING_KEY,
    ImportJobService,
    process_product_import_task,
)


class RetryRequested(RuntimeError):
    """Stands in for Celery's Retry exception in the task tests."""


@contextmanager
def _no_op_transaction(*_args, **_kwargs):
    yield


def _fake_self(*, retries=0, max_retries=3):
    fake = MagicMock()
    fake.request.id = "task-w3b"
    fake.request.retries = retries
    fake.max_retries = max_retries
    fake.retry.side_effect = RetryRequested("retry requested")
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


def _job(job_cls, *, status=ProductImportJobStatus.RUNNING, summary=None, template_id=None):
    job = MagicMock()
    job.id = 31
    job.tenant_id = 11
    job.user_id = 3
    job.total_rows = 0
    job.processed_rows = 0
    job.template_id = template_id
    job.original_filename = "products.csv"
    job.status = status
    job.summary = {} if summary is None else summary
    _configure_job(job_cls, job)
    return job


@pytest.fixture
def retry_job(db_session, sample_tenant):
    job = ProductImportJob(
        tenant_id=sample_tenant.id,
        status=ProductImportJobStatus.RUNNING,
        errors=[{"error": "first attempt"}],
        summary={},
    )
    db_session.add(job)
    db_session.flush()
    return job


class TestFailureHistory:
    def test_fail_job_appends_instead_of_overwriting(self, retry_job, db_session):
        ImportJobService.fail_job(retry_job.id, "second attempt")
        db_session.flush()

        assert [entry["error"] for entry in retry_job.errors] == ["first attempt", "second attempt"]
        assert retry_job.errors[-1].get("timestamp")
        assert retry_job.status == ProductImportJobStatus.FAILED

    def test_retry_failure_keeps_job_retryable_and_marks_pending(self, retry_job, db_session):
        ImportJobService.record_retry_failure(retry_job.id, "second attempt", retry_job.tenant_id)
        db_session.flush()

        assert [entry["error"] for entry in retry_job.errors] == ["first attempt", "second attempt"]
        assert retry_job.errors[-1]["retry_pending"] is True
        assert retry_job.summary[_RETRY_PENDING_KEY] is True
        # Not terminal: the redelivered message must still be allowed to run.
        assert retry_job.status == ProductImportJobStatus.RUNNING

    def test_fail_job_clears_retry_pending_and_marks_exhausted(self, retry_job, db_session):
        retry_job.summary = {_RETRY_PENDING_KEY: True}
        db_session.flush()

        ImportJobService.fail_job(retry_job.id, "final attempt", retry_exhausted=True)
        db_session.flush()

        assert [entry["error"] for entry in retry_job.errors] == ["first attempt", "final attempt"]
        assert _RETRY_PENDING_KEY not in retry_job.summary
        assert retry_job.summary[_RETRY_EXHAUSTED_KEY] is True
        assert retry_job.status == ProductImportJobStatus.FAILED


class TestCelerySkipGuard:
    def test_failed_job_is_skipped_without_opening_a_boundary(self):
        fake = _fake_self()
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction") as boundary,
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ProductImportService") as svc_cls,
        ):
            job = _job(job_cls, status=ProductImportJobStatus.FAILED)
            output = process_product_import_task.run.__func__(
                fake, job.id, base64.b64encode(b"x").decode(), "products.csv"
            )

        assert output == {"status": "skipped", "reason": "job is failed"}
        svc_cls.return_value.run_import.assert_not_called()
        boundary.assert_not_called()
        fake.retry.assert_not_called()

    def test_exhausted_retry_marker_is_skipped_even_when_status_is_running(self):
        fake = _fake_self()
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction") as boundary,
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ProductImportService") as svc_cls,
        ):
            job = _job(job_cls, summary={_RETRY_EXHAUSTED_KEY: True})
            output = process_product_import_task.run.__func__(
                fake, job.id, base64.b64encode(b"x").decode(), "products.csv"
            )

        assert output == {"status": "skipped", "reason": "job is running"}
        svc_cls.return_value.run_import.assert_not_called()
        boundary.assert_not_called()

    def test_running_job_with_retry_marker_still_runs(self):
        fake = _fake_self()
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction", _no_op_transaction),
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ProductImportService") as svc_cls,
        ):
            job = _job(job_cls, summary={_RETRY_PENDING_KEY: True})
            svc_cls.return_value.run_import.return_value = {"success": 1}
            output = process_product_import_task.run.__func__(
                fake, job.id, base64.b64encode(b"x").decode(), "products.csv"
            )

        assert output == {"status": "completed", "results": {"success": 1}}
        svc_cls.return_value.run_import.assert_called_once()


class TestCeleryFailureRecording:
    def test_non_final_failure_appends_error_without_terminal_marker(self):
        fake = _fake_self(retries=0, max_retries=3)
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction", _no_op_transaction),
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ProductImportService") as svc_cls,
            patch("services.import_job_service.ImportJobService.fail_job") as fail_job,
            patch("services.import_job_service.ImportJobService.record_retry_failure") as record,
            pytest.raises(RetryRequested),
        ):
            job = _job(job_cls)
            svc_cls.return_value.run_import.side_effect = RuntimeError("boom")
            process_product_import_task.run.__func__(
                fake, job.id, base64.b64encode(b"x").decode(), "products.csv", False, job.tenant_id
            )

        record.assert_called_once_with(job.id, "boom", job.tenant_id)
        fail_job.assert_not_called()
        fake.retry.assert_called_once()

    def test_final_failure_marks_job_failed_with_retry_exhausted(self):
        fake = _fake_self(retries=3, max_retries=3)
        with (
            patch("app.create_app", return_value=_fake_app()),
            patch("utils.db_safety.atomic_transaction", _no_op_transaction),
            patch("services.import_job_service.ProductImportJob") as job_cls,
            patch("services.import_job_service.ProductImportService") as svc_cls,
            patch("services.import_job_service.ImportJobService.fail_job") as fail_job,
            patch("services.import_job_service.ImportJobService.record_retry_failure") as record,
            pytest.raises(RetryRequested),
        ):
            job = _job(job_cls)
            svc_cls.return_value.run_import.side_effect = RuntimeError("final boom")
            process_product_import_task.run.__func__(
                fake, job.id, base64.b64encode(b"x").decode(), "products.csv", False, job.tenant_id
            )

        fail_job.assert_called_once_with(job.id, "final boom", retry_exhausted=True)
        record.assert_not_called()
