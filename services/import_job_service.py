# ARCH-LATE-IMPORT (allowlist): background import tasks run in Celery workers
# with no request/app context; create_app() binds db and extensions, and the
# tenant is carried explicitly through every query (the ORM guard is off).
"""Product Import Job Service - Background import processing with progress tracking."""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pandas as pd

from extensions import db
from models import (
    GLJournalEntry,
    Product,
    ProductImportJob,
    ProductImportJobStatus,
    ProductImportTemplate,
    ProductWarehouseStock,
    StockMovement,
)
from services.product_service import ProductService
from services.stock_service import StockService
from utils.gl_reference_types import GLRef
from utils.helpers import generate_sku

logger = logging.getLogger(__name__)

# No migration may be added for this work. The two extra audit payloads ride on
# the job's existing JSON ``summary`` column under private keys. Only the exact
# side effects a job created are ever reversed on rollback — a bulk delete by
# product id would also erase movements and posted GL entries from sales and
# purchases made *after* the import.
_ROLLBACK_ARTIFACTS_KEY = "_rollback_artifacts"
_UPLOAD_PAYLOAD_KEY = "_upload_payload"
# Celery retry bookkeeping rides in the same JSON summary. A non-final failure
# keeps the job retryable and records that a retry is pending; the final failure
# marks it FAILED and records that retries are exhausted. Neither needs a new
# column or migration.
_RETRY_PENDING_KEY = "_celery_retry_pending"
_RETRY_EXHAUSTED_KEY = "_celery_retry_exhausted"

_TERMINAL_JOB_STATUSES = frozenset(
    {
        ProductImportJobStatus.COMPLETED,
        ProductImportJobStatus.COMPLETED_WITH_ERRORS,
        ProductImportJobStatus.FAILED,
        ProductImportJobStatus.CANCELLED,
        ProductImportJobStatus.ROLLED_BACK,
        ProductImportJobStatus.DRY_RUN_COMPLETE,
    }
)


class NonRetryableImportError(ValueError):
    """An import failure that must not be retried by Celery (bad data/config)."""


def _job_artifacts(job: ProductImportJob) -> dict[str, list[int]]:
    """Return the mutable side-effect ledger stored on a job's summary."""
    summary = job.summary if isinstance(job.summary, dict) else {}
    artifacts = summary.get(_ROLLBACK_ARTIFACTS_KEY)
    if not isinstance(artifacts, dict):
        artifacts = {
            "stock_movement_ids": [],
            "gl_entry_ids": [],
            "warehouse_stock_ids": [],
        }
        summary[_ROLLBACK_ARTIFACTS_KEY] = artifacts
        job.summary = summary
    for key in ("stock_movement_ids", "gl_entry_ids", "warehouse_stock_ids"):
        if not isinstance(artifacts.get(key), list):
            artifacts[key] = []
    return artifacts


def _job_upload_payload(job: ProductImportJob) -> dict[str, Any] | None:
    summary = job.summary if isinstance(job.summary, dict) else {}
    payload = summary.get(_UPLOAD_PAYLOAD_KEY)
    return payload if isinstance(payload, dict) else None


# A small upload must not be able to stall a worker: a 16MB sheet can hold
# ~1M rows, and a tiny .xlsx zip can declare gigabytes of uncompressed sheet
# XML. Read at most MAX_IMPORT_ROWS + 1 rows (the extra row only tells us the
# file overflowed) and refuse the whole import before any processing. The
# decompressed-byte budget is checked on the zip's central directory before
# openpyxl ever inflates it.
MAX_IMPORT_ROWS = 2000
MAX_XLSX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024


def _row_limit_error() -> NonRetryableImportError:
    """The single message used when an import exceeds the row budget.

    Retrying an oversized file cannot make it smaller, so the task treats it
    as non-retryable instead of burning three backoffs on the same rejection.
    """
    return NonRetryableImportError(f"الملف يتجاوز الحد الأقصى ({MAX_IMPORT_ROWS} سطر). قسّمه إلى ملفات أصغر.")


def _retries_exhausted(task: Any) -> bool:
    """True on the attempt after which Celery has no retry left.

    The terminal FAILED marker is deferred until then so a redelivered retry
    message is not skipped while work is still pending.
    """
    try:
        retries = int(getattr(task.request, "retries", 0) or 0)
        max_retries = int(getattr(task, "max_retries", 3) or 0)
    except (TypeError, ValueError):
        return False
    return max_retries >= 0 and retries >= max_retries


class ImportJobService:
    """Service for managing product import background jobs."""

    # Progress update interval (rows)
    PROGRESS_UPDATE_INTERVAL = 10

    @staticmethod
    def create_job(
        tenant_id: int,
        user_id: int | None,
        file_content: bytes,
        filename: str,
        job_name: str | None = None,
        template_id: int | None = None,
        is_dry_run: bool = False,
    ) -> ProductImportJob:
        """Create a new import job record."""
        file_hash = hashlib.sha256(file_content).hexdigest()

        # Check for duplicate file
        existing = ProductImportJob.query.filter_by(
            tenant_id=tenant_id,
            file_hash=file_hash,
            status=ProductImportJobStatus.COMPLETED,
        ).first()
        if existing:
            logger.info(f"Duplicate file detected, returning existing job {existing.id}")
            return existing

        # A dry-run job must be executable later from its confirmation page,
        # and a cancelled/failed job must be retryable, without asking the
        # user to upload the file again. No new column is needed: the bytes
        # travel inside the existing JSON summary under a private key.
        import base64

        saved_summary: dict[str, Any] = {}
        if is_dry_run:
            saved_summary[_UPLOAD_PAYLOAD_KEY] = {
                "content_b64": base64.b64encode(file_content).decode("ascii"),
                "filename": filename,
            }

        job = ProductImportJob(
            tenant_id=tenant_id,
            user_id=user_id,
            job_name=job_name or f"Import {filename}",
            original_filename=filename,
            file_size=len(file_content),
            file_hash=file_hash,
            is_dry_run=is_dry_run,
            template_id=template_id,
            status=ProductImportJobStatus.PENDING,
            summary=saved_summary,
        )
        db.session.add(job)
        db.session.flush()
        return job

    @staticmethod
    def start_job(job_id: int) -> ProductImportJob:
        """Mark job as running."""
        job = ProductImportJob.query.get_or_404(job_id)
        job.status = ProductImportJobStatus.RUNNING
        job.started_at = datetime.now(UTC)
        db.session.flush()
        return job

    @staticmethod
    def update_progress(
        job_id: int,
        processed: int,
        success: int,
        errors: int,
        estimated_completion: datetime | None = None,
    ) -> ProductImportJob:
        """Update job progress."""
        job = ProductImportJob.query.get_or_404(job_id)
        job.processed_rows = processed
        job.success_count = success
        job.error_count = errors
        if estimated_completion:
            job.estimated_completion_at = estimated_completion
        db.session.flush()
        return job

    @staticmethod
    def complete_job(
        job_id: int,
        success_count: int,
        error_count: int,
        created_ids: list[int],
        updated_ids: list[int],
        errors: list[dict],
        warnings: list[dict],
        summary: dict,
    ) -> ProductImportJob:
        """Mark job as completed."""
        job = ProductImportJob.query.get_or_404(job_id)
        job.status = (
            ProductImportJobStatus.COMPLETED_WITH_ERRORS if error_count > 0 else ProductImportJobStatus.COMPLETED
        )
        job.completed_at = datetime.now(UTC)
        job.success_count = success_count
        job.error_count = error_count
        job.created_product_ids = created_ids
        job.updated_product_ids = updated_ids
        job.errors = errors
        job.warnings = warnings
        previous_summary = job.summary if isinstance(job.summary, dict) else {}
        # Keep the private payloads (uploaded bytes for confirm/retry and the
        # exact rollback artifact ids) across the final summary replacement.
        private_keys = {
            key: value
            for key, value in previous_summary.items()
            if key in (_UPLOAD_PAYLOAD_KEY, _ROLLBACK_ARTIFACTS_KEY)
        }
        job.summary = {
            "total_products_created": len(created_ids),
            "total_products_updated": len(updated_ids),
            "total_errors": error_count,
            "total_warnings": len(warnings),
            "duration_seconds": ((datetime.now(UTC) - job.started_at).total_seconds() if job.started_at else None),
            **private_keys,
        }
        db.session.flush()
        return job

    @staticmethod
    def _append_job_error(job: ProductImportJob, error: str, *, retry_pending: bool = False) -> None:
        """Keep every attempt's error instead of overwriting the failure history."""
        history = job.errors if isinstance(job.errors, list) else []
        entry: dict[str, object] = {"error": error, "timestamp": datetime.now(UTC).isoformat()}
        if retry_pending:
            entry["retry_pending"] = True
        history.append(entry)
        job.errors = history

    @staticmethod
    def fail_job(job_id: int, error: str, *, retry_exhausted: bool = False) -> ProductImportJob:
        """Mark a job as terminally failed, preserving the earlier error history."""
        job = ProductImportJob.query.get_or_404(job_id)
        job.status = ProductImportJobStatus.FAILED
        job.completed_at = datetime.now(UTC)
        ImportJobService._append_job_error(job, error)
        summary = job.summary if isinstance(job.summary, dict) else {}
        summary.pop(_RETRY_PENDING_KEY, None)
        if retry_exhausted:
            summary[_RETRY_EXHAUSTED_KEY] = True
        job.summary = summary
        db.session.flush()
        return job

    @staticmethod
    def record_retry_failure(job_id: int, error: str, tenant_id: int | None = None) -> ProductImportJob:
        """Record a failed attempt that Celery will retry.

        The job deliberately stays PENDING/RUNNING: marking it FAILED here would
        make the redelivered message hit the skip guard instead of retrying.
        """
        query = ProductImportJob.query.filter_by(id=job_id)
        if tenant_id is not None:
            query = query.filter_by(tenant_id=int(tenant_id))
        job = query.first_or_404()
        ImportJobService._append_job_error(job, error, retry_pending=True)
        summary = job.summary if isinstance(job.summary, dict) else {}
        summary[_RETRY_PENDING_KEY] = True
        job.summary = summary
        db.session.flush()
        return job

    @staticmethod
    def create_rollback_job(
        original_job_id: int,
        user_id: int | None,
        reason: str | None = None,
    ) -> ProductImportJob:
        """Create a rollback job for a completed import."""
        original = ProductImportJob.query.get_or_404(original_job_id)
        # The audit must name the actor performing the rollback, not the user
        # who ran the original import — they are often different people.
        actor_id = user_id if user_id is not None else original.user_id

        if original.status not in (
            ProductImportJobStatus.COMPLETED,
            ProductImportJobStatus.COMPLETED_WITH_ERRORS,
        ):
            raise ValueError("Can only rollback completed jobs")

        # One rollback per import: a second request while the first is queued
        # or running would replay the same deletes against an already-patched
        # database. A ROLLED_BACK import is terminal — no further rollback.
        from models.product_import_job import ProductImportRollbackLog

        existing_logs = ProductImportRollbackLog.query.filter_by(original_job_id=original.id).all()
        existing_rollbacks = ProductImportJob.query.filter_by(rollback_job_id=original.id, is_rollback=True).all()
        if existing_logs or existing_rollbacks:
            raise ValueError("This import already has a rollback — it cannot be rolled back twice")

        rollback_job = ProductImportJob(
            tenant_id=original.tenant_id,
            user_id=actor_id,
            job_name=f"Rollback of {original.job_name}",
            original_filename=original.original_filename,
            status=ProductImportJobStatus.PENDING,
            is_rollback=True,
            rollback_job_id=original.id,
        )
        db.session.add(rollback_job)
        db.session.flush()

        # Log the rollback
        log = ProductImportRollbackLog(
            original_job_id=original.id,
            rollback_job_id=rollback_job.id,
            user_id=actor_id,
            reason=reason or "Manual rollback",
        )
        db.session.add(log)

        db.session.flush()
        return rollback_job

    @staticmethod
    def rollback_guard_errors(job: ProductImportJob) -> list[str]:
        """Reasons why ``job`` may not be rolled back.

        A rollback is only safe when the import recorded the exact movements
        and GL entries it created and nothing has touched those products since.
        Anything else (a sale, a purchase, a manual adjustment) leaves an id
        that is not in the recorded set, and the rollback is refused loudly
        instead of silently erasing somebody else's posting.
        """
        from models import PurchaseLine, SaleLine

        if job.is_rollback:
            return ["A rollback job cannot itself be rolled back"]
        if job.status not in (
            ProductImportJobStatus.COMPLETED,
            ProductImportJobStatus.COMPLETED_WITH_ERRORS,
        ):
            return ["Can only rollback completed jobs"]

        tenant_id = int(job.tenant_id)
        product_ids = [int(pid) for pid in (job.created_product_ids or [])]
        product_ids += [int(pid) for pid in (job.updated_product_snapshots or {})]
        if not product_ids:
            return []

        summary = job.summary if isinstance(job.summary, dict) else {}
        artifacts = summary.get(_ROLLBACK_ARTIFACTS_KEY)
        if (
            not isinstance(artifacts, dict)
            or not artifacts.get("gl_entry_ids")
            and not artifacts.get("stock_movement_ids")
        ):
            # Legacy jobs predating exact artifact tracking cannot be undone
            # safely — their stock may have been sold since the import.
            return ["This job predates precise rollback tracking and cannot be rolled back safely"]

        known_movements = {int(mid) for mid in artifacts.get("stock_movement_ids", [])}
        known_entries = {int(eid) for eid in artifacts.get("gl_entry_ids", [])}
        errors: list[str] = []

        movements = StockMovement.query.filter(
            StockMovement.tenant_id == tenant_id,
            StockMovement.product_id.in_(product_ids),
        ).all()
        extra_movements = [m for m in movements if int(m.id) not in known_movements]
        if extra_movements:
            errors.append(f"{len(extra_movements)} stock movement(s) created after this import — rollback refused")

        entries = GLJournalEntry.query.filter(
            GLJournalEntry.tenant_id == tenant_id,
            GLJournalEntry.reference_id.in_(product_ids),
        ).all()
        extra_entries = [e for e in entries if int(e.id) not in known_entries]
        if extra_entries:
            errors.append(f"{len(extra_entries)} GL entry(ies) posted after this import — rollback refused")

        sale_lines = SaleLine.query.filter(
            SaleLine.tenant_id == tenant_id,
            SaleLine.product_id.in_(product_ids),
        ).count()
        purchase_lines = PurchaseLine.query.filter(
            PurchaseLine.tenant_id == tenant_id,
            PurchaseLine.product_id.in_(product_ids),
        ).count()
        if sale_lines or purchase_lines:
            errors.append(
                f"{sale_lines} sale line(s) and {purchase_lines} purchase line(s) reference these products — "
                "rollback refused"
            )
        return errors


class ProductImportService:
    """Core product import logic with dry-run, templates, and background support."""

    # Optional Celery progress reporter, attached by the background worker.
    _celery_state_callback: Any = None

    # Column mappings (English -> internal field)
    DEFAULT_COLUMN_MAP = {
        "name": "name",
        "name_ar": "name_ar",
        "price": "regular_price",
        "cost": "cost_price",
        "cost_price": "cost_price",
        "stock": "current_stock",
        "quantity": "current_stock",
        "sku": "sku",
        "barcode": "barcode",
        "description": "description",
        "category": "category",
        "warranty": "warranty_days",
        "warranty_days": "warranty_days",
        "part_number": "part_number",
        "unit": "unit",
        "min_stock": "min_stock_alert",
        "location": "location",
        "country": "country_of_origin",
        "weight": "weight",
        "volume": "volume",
    }

    REQUIRED_FIELDS = ["name", "regular_price"]

    def __init__(self, tenant_id: int, user_id: int | None = None):
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.warehouse = ProductService.get_default_warehouse(tenant_id)
        self._template: ProductImportTemplate | None = None

    def set_template(self, template: ProductImportTemplate):
        """Apply a saved template."""
        self._template = template

    def _resolve_column_map(self) -> dict[str, str]:
        """Get effective column mapping."""
        if self._template and self._template.column_mapping:
            return self._template.column_mapping
        return self.DEFAULT_COLUMN_MAP

    def _get_required_fields(self) -> list[str]:
        if self._template and self._template.required_fields:
            return self._template.required_fields
        return self.REQUIRED_FIELDS

    def _get_default_values(self) -> dict:
        if self._template and self._template.default_values:
            return self._template.default_values
        return {}

    def _read_dataframe(self, file_content: bytes, filename: str) -> pd.DataFrame:
        """Read file into DataFrame with proper encoding handling and hard caps."""
        import io
        import zipfile

        file_io = io.BytesIO(file_content)

        if filename.lower().endswith(".csv"):
            # Try multiple encodings. nrows=limit+1 leaves exactly one sentinel
            # row to recognise overflow without materialising the whole file.
            for encoding in ["utf-8", "utf-8-sig", "cp1256", "iso-8859-6", "windows-1256"]:
                try:
                    file_io.seek(0)
                    df = pd.read_csv(file_io, encoding=encoding, nrows=MAX_IMPORT_ROWS + 1)
                    self._enforce_row_limit(df)
                    return df
                except UnicodeDecodeError:
                    continue
            # Last resort
            file_io.seek(0)
            df = pd.read_csv(file_io, encoding="utf-8", on_bad_lines="skip", nrows=MAX_IMPORT_ROWS + 1)
            self._enforce_row_limit(df)
            return df

        # .xlsx is a zip. Its central directory declares the uncompressed size
        # of every member; sum those sizes before handing the bytes to
        # openpyxl, so a zip bomb cannot allocate unbounded memory in the
        # worker. Reading the directory does not inflate any member.
        file_io.seek(0)
        try:
            with zipfile.ZipFile(file_io) as archive:
                declared_uncompressed = sum(info.file_size for info in archive.infolist())
        except zipfile.BadZipFile:
            # Not a workbook at all: let read_excel give the original, useful
            # failure instead of masking it as a decompression problem.
            declared_uncompressed = 0
        if declared_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
            raise ValueError(
                f"حجم الملف غير المضغوط يتجاوز الحد الآمن ({MAX_XLSX_UNCOMPRESSED_BYTES // (1024 * 1024)} ميجابايت)."
            )

        file_io.seek(0)
        df = pd.read_excel(file_io, engine="openpyxl", nrows=MAX_IMPORT_ROWS + 1)
        self._enforce_row_limit(df)
        return df

    @staticmethod
    def _enforce_row_limit(df: pd.DataFrame) -> None:
        """Reject a frame that read one row past the import budget."""
        if len(df) > MAX_IMPORT_ROWS:
            raise _row_limit_error()

    def _normalize_dataframe(self, df: pd.DataFrame) -> pd.DataFrame:
        """Normalize column names and apply template mapping."""
        df = df.copy()
        df.columns = df.columns.str.lower().str.strip()

        for src, target in self._resolve_column_map().items():
            src_lower = src.lower().strip()
            if src_lower in df.columns:
                df = df.rename(columns={src_lower: target})

        # Apply default values
        defaults = self._get_default_values()
        for field, default in defaults.items():
            if field not in df.columns:
                df[field] = default

        return df

    def _validate_row(self, row: pd.Series, row_num: int) -> list[str]:
        """Validate a single row, return list of errors."""
        errors = []

        for field in self._get_required_fields():
            if field not in row or pd.isna(row.get(field)) or str(row.get(field, "")).strip() == "":
                errors.append(f"Row {row_num}: Missing required field '{field}'")

        # Validate price
        price = row.get("regular_price")
        if price is not None:
            try:
                price_val = float(price)
                if price_val < 0:
                    errors.append(f"Row {row_num}: Price cannot be negative")
            except (ValueError, TypeError):
                errors.append(f"Row {row_num}: Invalid price value '{price}'")

        # Validate cost
        cost = row.get("cost_price")
        if cost is not None:
            try:
                float(cost)
            except (ValueError, TypeError):
                errors.append(f"Row {row_num}: Invalid cost value '{cost}'")

        # Validate stock
        stock = row.get("current_stock")
        if stock is not None:
            try:
                float(stock)
            except (ValueError, TypeError):
                errors.append(f"Row {row_num}: Invalid stock value '{stock}'")

        # Validate warranty
        warranty = row.get("warranty_days")
        if warranty is not None:
            try:
                int(warranty)
            except (ValueError, TypeError):
                errors.append(f"Row {row_num}: Invalid warranty days '{warranty}'")

        return errors

    def _resolve_category(self, category_name: str | None) -> int | None:
        """Resolve category name to ID, creating if needed."""
        if not category_name or pd.isna(category_name):
            return None

        cat_name = str(category_name).strip()
        cat = ProductService.find_category_by_name(self.tenant_id, cat_name)
        if cat:
            return cat.id

        # Create new category
        new_cat = ProductService.create_category(name=cat_name, tenant_id=self.tenant_id)
        db.session.flush()
        return new_cat.id

    def _resolve_sku_barcode(self, row: pd.Series) -> tuple[str, str]:
        """Resolve SKU and barcode, generating if missing."""
        sku = str(row.get("sku", "")).strip() if not pd.isna(row.get("sku")) else ""
        barcode = str(row.get("barcode", "")).strip() if not pd.isna(row.get("barcode")) else ""

        if not sku or sku.lower() in ("nan", "none", ""):
            sku = generate_sku()

        if not barcode or barcode.lower() in ("nan", "none", ""):
            barcode = sku

        return sku, barcode

    def _process_row(
        self,
        row: pd.Series,
        row_num: int,
        update_existing: bool = False,
        job: ProductImportJob | None = None,
    ) -> tuple[bool, dict[str, int | str] | None, list[str]]:
        """Process a single row, return (success, product_data, errors)."""
        errors = self._validate_row(row, row_num)
        if errors:
            return False, None, errors

        # Resolve SKU/Barcode
        sku, barcode = self._resolve_sku_barcode(row)

        # Check for duplicate
        existing = ProductService.find_duplicate_product(sku, barcode, self.tenant_id)

        if existing:
            if not update_existing:
                return False, None, [f"Row {row_num}: Duplicate SKU/Barcode ({sku}/{barcode})"]

            # Capture snapshot of existing product before update
            if job is not None:
                snapshot = {
                    "name": existing.name,
                    "regular_price": str(existing.regular_price),
                    "cost_price": str(existing.cost_price) if existing.cost_price else None,
                    "warranty_days": existing.warranty_days,
                    "part_number": existing.part_number,
                    "unit": existing.unit,
                    "category_id": existing.category_id,
                    "barcode": existing.barcode,
                    "sku": existing.sku,
                }
                # Store snapshot keyed by product ID
                if job.updated_product_snapshots is None:
                    job.updated_product_snapshots = {}
                job.updated_product_snapshots[str(existing.id)] = snapshot
                db.session.flush()

            # Update existing product
            existing.name = str(row["name"]).strip()
            existing.regular_price = Decimal(str(row["regular_price"]))
            if "cost_price" in row and not pd.isna(row.get("cost_price")):
                existing.cost_price = Decimal(str(row["cost_price"]))
            existing.warranty_days = int(row.get("warranty_days", 0) or 0)
            product = existing
            action = "updated"
        else:
            # Create new product
            category_id = self._resolve_category(row.get("category"))
            product = ProductService.create_product(
                name=str(row["name"]).strip(),
                regular_price=Decimal(str(row["regular_price"])),
                cost_price=Decimal(str(row.get("cost_price", 0))) if not pd.isna(row.get("cost_price")) else None,
                sku=sku,
                barcode=barcode,
                part_number=str(row.get("part_number", "")).strip() if not pd.isna(row.get("part_number")) else "",
                warranty_days=int(row.get("warranty_days", 0) or 0),
                category_id=category_id,
                unit=str(row.get("unit", "قطعة")).strip() if not pd.isna(row.get("unit")) else "قطعة",
                tenant_id=self.tenant_id,
            )
            db.session.add(product)
            db.session.flush()
            action = "created"

        # Handle opening stock. Record every side effect this row creates so
        # a later rollback removes exactly these rows — never "all movements
        # for the product", which would also erase later sales and purchases.
        stock = row.get("current_stock")
        if stock is not None and not pd.isna(stock):
            stock_qty = Decimal(str(stock))
            if stock_qty > 0:
                gl_before: set[int] = set()
                if job is not None:
                    gl_before = {
                        int(entry.id)
                        for entry in GLJournalEntry.query.filter(
                            GLJournalEntry.tenant_id == self.tenant_id,
                            GLJournalEntry.reference_id == product.id,
                            GLJournalEntry.reference_type == GLRef.PRODUCT_CREATION,
                        ).all()
                    }
                movement = StockService.add_opening_stock(
                    product_id=product.id,
                    quantity=stock_qty,
                    notes="مخزون افتتاحي من استيراد",
                    warehouse_id=self.warehouse.id if self.warehouse else None,
                )
                if job is not None:
                    artifacts = _job_artifacts(job)
                    if movement is not None and movement.id is not None:
                        artifacts["stock_movement_ids"].append(int(movement.id))
                    gl_after = {
                        int(entry.id)
                        for entry in GLJournalEntry.query.filter(
                            GLJournalEntry.tenant_id == self.tenant_id,
                            GLJournalEntry.reference_id == product.id,
                            GLJournalEntry.reference_type == GLRef.PRODUCT_CREATION,
                        ).all()
                    }
                    artifacts["gl_entry_ids"].extend(sorted(gl_after - gl_before))
                    if self.warehouse is not None:
                        warehouse_stock = ProductWarehouseStock.query.filter_by(
                            product_id=product.id,
                            warehouse_id=self.warehouse.id,
                            tenant_id=self.tenant_id,
                        ).first()
                        if (
                            warehouse_stock is not None
                            and int(warehouse_stock.id) not in artifacts["warehouse_stock_ids"]
                        ):
                            artifacts["warehouse_stock_ids"].append(int(warehouse_stock.id))
                    db.session.flush()

        return (
            True,
            {
                "id": product.id,
                "name": product.name,
                "sku": product.sku,
                "action": action,
            },
            [],
        )

    def process_dataframe(
        self,
        df: pd.DataFrame,
        update_existing: bool = False,
        dry_run: bool = False,
        job: ProductImportJob | None = None,
        progress_callback: Any | None = None,
    ) -> dict:
        """Process entire DataFrame, return results."""
        results: dict[str, object] = {
            "success": 0,
            "errors": 0,
            "errors_detail": [],
            "warnings": [],
            "created_ids": [],
            "updated_ids": [],
            "summary": {},
        }

        # Type hints for static type checking
        success_count: int = 0
        errors_count: int = 0
        errors_detail: list[dict[str, object]] = []
        created_ids: list[int] = []
        updated_ids: list[int] = []

        # The file path already caps rows in _read_dataframe. Direct callers
        # (the bulk JSON API) hand us a DataFrame of arbitrary size, so the
        # budget is enforced here too. Return the same results envelope with
        # an explicit rejection instead of iterating a million rows.
        if len(df) > MAX_IMPORT_ROWS:
            error_message = str(_row_limit_error())
            results["rejected"] = True
            results["error"] = error_message
            results["errors"] = 1
            results["errors_detail"] = [{"row": MAX_IMPORT_ROWS + 1, "error": error_message, "data": {}}]
            results["summary"] = {
                "total_processed": 0,
                "created": 0,
                "updated": 0,
                "errors": 1,
            }
            return results

        # Normalize here so direct callers (bulk API) get the same column
        # mapping as the file path. Idempotent: run_import already normalized,
        # and a column already named like an internal field is left alone.
        df = self._normalize_dataframe(df)

        processed_so_far = 0
        for idx, row in df.iterrows():
            processed_so_far += 1
            row_num = idx + 2  # 1-indexed + header
            if progress_callback is not None and processed_so_far % ImportJobService.PROGRESS_UPDATE_INTERVAL == 0:
                progress_callback(processed_so_far, success_count, errors_count)
            if dry_run:
                # Preview only: validate generously but never write.
                dry_errors = self._validate_row(row, row_num)
                if dry_errors:
                    errors_count += 1
                    errors_detail.extend([{"row": row_num, "error": e, "data": row.to_dict()} for e in dry_errors])
                    continue
                success_count += 1
                continue
            success, data, errors = self._process_row(row, idx + 2, update_existing, job)

            if errors:
                errors_count += 1
                errors_detail.extend([{"row": row_num, "error": e, "data": row.to_dict()} for e in errors])
                continue

            if data:
                # Type ignores needed because the type checker can't infer exact types from dict[str, int | str]
                action: str = data["action"]  # type: ignore[assignment]
                product_id: int = data["id"]  # type: ignore[assignment]
                if action == "created":
                    created_ids.append(product_id)
                else:
                    updated_ids.append(product_id)
                success_count += 1

        results["success"] = success_count
        results["errors"] = errors_count
        results["errors_detail"] = errors_detail
        results["created_ids"] = created_ids
        results["updated_ids"] = updated_ids
        results["summary"] = {
            "total_processed": len(df),
            "created": len(created_ids),
            "updated": len(updated_ids),
            "errors": errors_count,
        }
        return results

    def run_import(
        self,
        file_content: bytes,
        filename: str,
        job: ProductImportJob | None = None,
        update_existing: bool = False,
    ) -> dict:
        """Main entry point for import (can run sync or be called from Celery)."""
        if job:
            ImportJobService.start_job(job.id)

        try:
            # Read and normalize
            df = self._read_dataframe(file_content, filename)
            original_rows = len(df)

            if job:
                job.total_rows = original_rows
                db.session.flush()

            df = self._normalize_dataframe(df)

            # Process. total_rows is already persisted above, before the first
            # progress update, so a poller never divides by zero.
            def _report_progress(processed: int, success: int, errors: int) -> None:
                if job is not None:
                    ImportJobService.update_progress(job.id, processed, success, errors)
                reporter = getattr(self, "_celery_state_callback", None)
                if reporter is not None:
                    reporter(processed, success, errors)

            results = self.process_dataframe(
                df,
                update_existing=update_existing,
                dry_run=job.is_dry_run if job else False,
                job=job,
                progress_callback=_report_progress if job else None,
            )

            # An oversized frame is rejected, not partially imported: surface
            # the reason through the existing fail_job/re-raise envelope.
            if results.get("rejected"):
                raise ValueError(str(results.get("error") or _row_limit_error()))

            # Update job progress
            if job:
                job.processed_rows = results["summary"]["total_processed"]
                job.success_count = results["success"]
                job.error_count = results["errors"]
                job.errors = results["errors_detail"]
                db.session.flush()

            if job and job.is_dry_run:
                job.status = ProductImportJobStatus.DRY_RUN_COMPLETE
                job.completed_at = datetime.now(UTC)
                db.session.flush()
                return {"dry_run": True, "preview": results}

            if not job or not job.is_dry_run:
                # Caller (route or Celery task) manages transaction boundary
                pass

            if job:
                ImportJobService.complete_job(
                    job_id=job.id,
                    success_count=results["success"],
                    error_count=results["errors"],
                    created_ids=results["created_ids"],
                    updated_ids=results["updated_ids"],
                    errors=results["errors_detail"],
                    warnings=results.get("warnings", []),
                    summary=results["summary"],
                )

            return results

        except Exception as e:
            logger.exception(f"Import failed: {e}")
            if job:
                ImportJobService.fail_job(job.id, str(e))
            raise


# Celery Tasks
from services.celery_tasks import celery


@celery.task(bind=True, max_retries=3, default_retry_delay=60)
def process_product_import_task(
    self,
    job_id: int,
    file_content_b64: str,
    filename: str,
    update_existing: bool = False,
    tenant_id: int | None = None,
):
    """Celery task for background product import.

    ``tenant_id`` is optional only so an already-queued message keeps working;
    it is the tenant the job belongs to and it is what every query in this
    task is filtered by. A Celery task has no request context, so the ORM
    tenant guard is OFF inside it and nothing else would scope the work.
    """
    import base64
    import logging

    logger = logging.getLogger(__name__)

    from app import create_app

    app = create_app()

    from utils.db_safety import atomic_transaction

    with app.app_context():
        try:
            # Read the job and decide whether it may run BEFORE opening a
            # commit boundary. A skipped message must not commit anything.
            job_query = ProductImportJob.query.filter_by(id=job_id)
            if tenant_id is not None:
                job_query = job_query.filter_by(tenant_id=int(tenant_id))
            job = job_query.first_or_404()

            # FAILED is terminal too: a redelivered message after a final
            # failure (or a user retry that was queued twice) must never start
            # the import again. The retry marker is the other terminal signal.
            summary = job.summary if isinstance(job.summary, dict) else {}
            if job.status in _TERMINAL_JOB_STATUSES or summary.get(_RETRY_EXHAUSTED_KEY):
                status = job.status.value if hasattr(job.status, "value") else str(job.status)
                if status in (
                    ProductImportJobStatus.CANCELLED.value,
                    ProductImportJobStatus.ROLLED_BACK.value,
                    ProductImportJobStatus.FAILED.value,
                ) or summary.get(_RETRY_EXHAUSTED_KEY):
                    return {"status": "skipped", "reason": f"job is {status}"}
                # Idempotency: a redelivered message must not import twice.
                return {"status": "skipped", "reason": "job already finished"}

            with atomic_transaction("background_import"):
                job.celery_task_id = self.request.id
                # This is a fresh attempt: the previous failure's retry marker
                # must not survive into the new run. A rollback restores it.
                attempt_summary = job.summary if isinstance(job.summary, dict) else {}
                attempt_summary.pop(_RETRY_PENDING_KEY, None)
                job.summary = attempt_summary
                db.session.flush()

                service = ProductImportService(job.tenant_id, job.user_id)
                if job.template_id:
                    template = ProductImportTemplate.query.filter_by(
                        id=job.template_id, tenant_id=job.tenant_id
                    ).first()
                    if template:
                        service.set_template(template)

                # total_rows is persisted by run_import before the first
                # progress callback, so the first update_state already carries
                # a meaningful denominator (never zero/total=None).
                def _celery_progress(processed: int, success: int, errors: int) -> None:
                    self.update_state(
                        state="PROGRESS",
                        meta={
                            "current": processed,
                            "total": int(job.total_rows or 0),
                            "status": f"Processed {processed} of {job.total_rows or 0} rows",
                            "success": success,
                            "errors": errors,
                        },
                    )

                # Attach the Celery reporter on the instance instead of adding
                # a keyword to run_import (keeps every existing caller intact).
                service._celery_state_callback = _celery_progress
                results = service.run_import(
                    # Decode the uploaded bytes, never the filename. The old
                    # code fed "products.xlsx" to b64decode and every job died.
                    file_content=base64.b64decode(file_content_b64),
                    filename=filename or job.original_filename,
                    job=job,
                    update_existing=update_existing,
                )
                self.update_state(
                    state="PROGRESS",
                    meta={
                        "current": int(job.processed_rows or 0),
                        "total": int(job.total_rows or 0),
                        "status": "Import finished",
                    },
                )

            return {"status": "completed", "results": results}

        except NonRetryableImportError as exc:
            logger.warning("Import %s rejected permanently: %s", job_id, exc)
            with atomic_transaction("import_task_nonretryable"):
                try:
                    ImportJobService.fail_job(job_id, str(exc))
                except Exception as record_error:
                    # A missing/deleted job must not turn a permanent rejection
                    # into a success or hide why the task failed.
                    logger.warning("Could not record failure for import job %s: %s", job_id, record_error)
            return {"status": "failed", "error": str(exc), "retryable": False}

        except Exception as exc:
            logger.exception(f"Import task failed: {exc}")
            # The outer transaction rolled back on the exception. Record the
            # failure in a SEPARATE boundary — a nested atomic_transaction
            # would commit the partial import before retry re-runs it. The
            # terminal FAILED marker is deferred until the last attempt, so a
            # redelivered retry still passes the skip guard above.
            with atomic_transaction("import_task_fail"):
                try:
                    if _retries_exhausted(self):
                        ImportJobService.fail_job(job_id, str(exc), retry_exhausted=True)
                    else:
                        ImportJobService.record_retry_failure(job_id, str(exc), tenant_id)
                except Exception as record_error:
                    # Keep the original reason (already logged above) and the
                    # retry: a failed audit write must not replace it.
                    logger.warning("Could not record failure for import job %s: %s", job_id, record_error)
            raise self.retry(exc=exc)


@celery.task
def process_product_import_rollback_task(rollback_job_id: int):
    """Celery task for rolling back an import job."""
    from app import create_app

    app = create_app()

    from utils.db_safety import atomic_transaction

    with app.app_context():
        from models.product_import_job import ProductImportRollbackLog

        # Idempotency check outside the write boundary: a redelivered rollback
        # message must be a no-op, not a second round of deletes.
        rollback_job = ProductImportJob.query.filter_by(id=rollback_job_id).first_or_404()
        if rollback_job.status == ProductImportJobStatus.ROLLED_BACK:
            return {"status": "already_rolled_back"}

        try:
            with atomic_transaction("import_rollback"):
                # No request context here, so the ORM tenant guard is off. The
                # rollback carries the tenant explicitly and scopes every read
                # and every bulk delete by it. Every delete is further limited
                # to the exact ids recorded when the import ran.
                rollback_job = ProductImportJob.query.filter_by(id=rollback_job_id).first_or_404()
                tenant_id = int(rollback_job.tenant_id)
                original_job = (
                    ProductImportJob.query.filter_by(id=rollback_job.rollback_job_id, tenant_id=tenant_id).first()
                    if rollback_job.rollback_job_id
                    else None
                )
                if not original_job:
                    raise NonRetryableImportError("Original job not found")

                if not ProductImportRollbackLog.query.filter_by(rollback_job_id=rollback_job.id).first():
                    guard_errors = ImportJobService.rollback_guard_errors(original_job)
                    if guard_errors:
                        raise NonRetryableImportError("; ".join(guard_errors))

                summary = original_job.summary if isinstance(original_job.summary, dict) else {}
                artifacts = summary.get(_ROLLBACK_ARTIFACTS_KEY) or {}
                movement_ids = sorted({int(mid) for mid in artifacts.get("stock_movement_ids", [])})
                gl_ids = sorted({int(eid) for eid in artifacts.get("gl_entry_ids", [])})
                warehouse_stock_ids = sorted({int(sid) for sid in artifacts.get("warehouse_stock_ids", [])})
                created_ids = [int(pid) for pid in (original_job.created_product_ids or [])]

                rolled_back_stock_movements: list[int] = []
                rolled_back_gl_entries: list[int] = []

                if movement_ids:
                    existing_movements = [
                        int(m.id)
                        for m in StockMovement.query.filter(
                            StockMovement.tenant_id == tenant_id,
                            StockMovement.id.in_(movement_ids),
                        ).all()
                    ]
                    StockMovement.query.filter(
                        StockMovement.tenant_id == tenant_id,
                        StockMovement.id.in_(movement_ids),
                    ).delete(synchronize_session=False)
                    rolled_back_stock_movements.extend(existing_movements)

                if gl_ids:
                    existing_entries = [
                        int(e.id)
                        for e in GLJournalEntry.query.filter(
                            GLJournalEntry.tenant_id == tenant_id,
                            GLJournalEntry.id.in_(gl_ids),
                        ).all()
                    ]
                    GLJournalEntry.query.filter(
                        GLJournalEntry.tenant_id == tenant_id,
                        GLJournalEntry.id.in_(gl_ids),
                    ).delete(synchronize_session=False)
                    rolled_back_gl_entries.extend(existing_entries)

                if warehouse_stock_ids:
                    ProductWarehouseStock.query.filter(
                        ProductWarehouseStock.tenant_id == tenant_id,
                        ProductWarehouseStock.id.in_(warehouse_stock_ids),
                    ).delete(synchronize_session=False)

                # Delete only the products this job created, and only if the
                # guard above found no later activity against them.
                rolled_back_product_ids: list[int] = []
                for pid in created_ids:
                    product = Product.query.filter_by(id=pid, tenant_id=tenant_id).first()
                    if product:
                        db.session.delete(product)
                        rolled_back_product_ids.append(pid)

                # Restore updated products from their pre-import snapshots.
                snapshots = original_job.updated_product_snapshots or {}
                for pid_str, snapshot in snapshots.items():
                    pid = int(pid_str)
                    product = Product.query.filter_by(id=pid, tenant_id=tenant_id).first()
                    if product:
                        product.name = snapshot.get("name", product.name)
                        product.regular_price = Decimal(str(snapshot.get("regular_price") or "0"))
                        cost_price = snapshot.get("cost_price")
                        product.cost_price = Decimal(str(cost_price)) if cost_price else None
                        product.warranty_days = snapshot.get("warranty_days", product.warranty_days)
                        product.part_number = snapshot.get("part_number", product.part_number)
                        product.unit = snapshot.get("unit", product.unit)
                        product.category_id = snapshot.get("category_id", product.category_id)
                        product.barcode = snapshot.get("barcode", product.barcode)
                        product.sku = snapshot.get("sku", product.sku)
                db.session.flush()

                log = ProductImportRollbackLog(
                    original_job_id=original_job.id,
                    rollback_job_id=rollback_job.id,
                    user_id=rollback_job.user_id,
                    rolled_back_product_ids=rolled_back_product_ids,
                    rolled_back_stock_movements=rolled_back_stock_movements,
                    rolled_back_gl_entries=rolled_back_gl_entries,
                    reason="Automated rollback via background job (exact recorded artifacts only)",
                )
                db.session.add(log)

                # Both jobs are terminal after a successful, idempotent undo.
                original_job.status = ProductImportJobStatus.ROLLED_BACK
                original_job.completed_at = datetime.now(UTC)
                rollback_job.status = ProductImportJobStatus.ROLLED_BACK
                rollback_job.completed_at = datetime.now(UTC)
                db.session.flush()

            return {
                "status": "rolled_back",
                "deleted_products": len(rolled_back_product_ids),
                "restored_products": len(snapshots),
            }
        except Exception as exc:
            with atomic_transaction("import_rollback_fail"):
                try:
                    failed = ProductImportJob.query.filter_by(id=rollback_job_id).first()
                    if failed and failed.status not in _TERMINAL_JOB_STATUSES:
                        ImportJobService.fail_job(rollback_job_id, str(exc))
                except Exception as record_error:
                    # The rollback genuinely failed; never answer success and
                    # never let a broken audit write overwrite that reason.
                    logger.warning("Could not record rollback failure for job %s: %s", rollback_job_id, record_error)
            raise NonRetryableImportError(str(exc)) from exc
