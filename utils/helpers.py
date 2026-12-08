import logging
import os
import random
import re
import time
import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app, request
from sqlalchemy.exc import IntegrityError
from werkzeug.utils import secure_filename

from extensions import db
from utils.validators import validate_file_signature

logger = logging.getLogger(__name__)


def sanitize_error_message(exc: Exception) -> str:
    """Return a user-safe error message that hides internal details."""
    msg = str(exc)
    internal_patterns = [
        r"(?i)column\s+\"?\w+\"?\s+does\s+not\s+exist",
        r"(?i)relation\s+\"?\w+\"?\s+does\s+not\s+exist",
        r"(?i)syntax\s+error\s+at",
        r"(?i)permission\s+denied",
        r"(?i)FATAL:\s+",
        r"(?i)psycopg2\.\w+",
        r"(?i)sqlalchemy\.\w+",
        r"(?i)Traceback\s+\(most\s+recent",
    ]
    for pat in internal_patterns:
        if re.search(pat, msg):
            current_app.logger.warning("Sanitized DB error: %s", msg)
            return "An internal database error occurred. Please check the logs for details."
    if len(msg) > 200:
        current_app.logger.warning("Sanitized long error: %s", msg[:500])
        return "An internal error occurred. Please check the logs for details."
    return msg


def _normalize_branch_code(branch_code):
    if not branch_code:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9]", "", str(branch_code).upper())
    return cleaned or None


def _resolve_branch_code(branch_code=None, branch_id=None):
    normalized = _normalize_branch_code(branch_code)
    if normalized:
        return normalized

    if not branch_id:
        return None

    try:
        from models import Branch

        branch = db.session.get(Branch, int(branch_id))
        if branch and getattr(branch, "code", None):
            normalized = _normalize_branch_code(branch.code)
            if normalized:
                return normalized
    except Exception:
        logger.debug("Failed to resolve branch code from Branch model", exc_info=True)

    return f"BR{int(branch_id):02d}"


def _build_number_pattern(prefix, resolved_branch_code, year):
    if resolved_branch_code:
        return f"{prefix}-{resolved_branch_code}-{year}-%"
    return f"{prefix}-{year}-%"


def _parse_sequence_suffix(number_value):
    try:
        return int(str(number_value).split("-")[-1])
    except (TypeError, ValueError):
        return None


def generate_number(
    prefix,
    model,
    field_name="sale_number",
    date_format="%Y",
    branch_code=None,
    branch_id=None,
    tenant_id=None,
):
    """
    Generate a document number using the centralized DocumentSequenceService
    which provides atomic row-level locking (SELECT FOR UPDATE) on the sequence row.
    No legacy fallback: a sequence-backed model requires tenant_id.
    """
    sequence_code = _model_field_to_sequence_code(model, field_name)

    if sequence_code and tenant_id is None:
        raise ValueError(f"tenant_id is required for sequenced document {field_name}")

    if sequence_code and tenant_id is not None:
        from services.document_sequence_service import DocumentSequenceService

        return DocumentSequenceService.next_number(
            tenant_id=tenant_id,
            code=sequence_code,
            branch_code=branch_code,
            prefix=prefix,
        )

    # Legacy fallback for models without sequence or when tenant_id is None
    year = datetime.now().strftime(date_format)

    resolved_branch_code = _resolve_branch_code(branch_code=branch_code, branch_id=branch_id)
    pattern = _build_number_pattern(prefix, resolved_branch_code, year)

    q = db.session.query(model).filter(getattr(model, field_name).like(pattern))
    if tenant_id is not None and hasattr(model, "tenant_id"):
        q = q.filter(model.tenant_id == tenant_id)
    # SELECT FOR UPDATE to serialize concurrent number generation and
    # reduce (but not eliminate) race conditions.  Callers that need
    # guaranteed uniqueness should use generate_number_and_save() which
    # retries on IntegrityError.
    latest = q.order_by(getattr(model, field_name).desc()).with_for_update(of=model).first()

    if latest:
        last_number = _parse_sequence_suffix(getattr(latest, field_name))
        next_number = (last_number + 1) if last_number is not None else 1
    else:
        next_number = 1

    if resolved_branch_code:
        return f"{prefix}-{resolved_branch_code}-{year}-{next_number:04d}"
    return f"{prefix}-{year}-{next_number:04d}"


def _model_field_to_sequence_code(model, field_name: str) -> str | None:
    """Map (model, field_name) to DocumentSequence code."""
    model_name = model.__name__.lower() if hasattr(model, "__name__") else str(model).lower()

    # Direct model name mappings
    model_to_code = {
        "sale": "sale",
        "purchase": "purchase",
        "purchasereturn": "return",
        "productreturn": "return",
        "payment": "payment",
        "receipt": "receipt",
        "cheque": "cheque",
        "shipment": "shipment",
        "fixedasset": "asset",
        "purchaserequisition": "purchase_requisition",
        "purchaseorder": "purchase_order",
        "goodsreceipt": "goods_receipt",
        "quotation": "quotation",
        "bankreconciliation": "bank_reconciliation",
        "budget": "budget",
        "warehousetransfer": "transfer",
        "expense": "expense",
    }

    return model_to_code.get(model_name)


def generate_number_and_save(
    prefix,
    model,
    field_name,
    save_func,
    date_format="%Y",
    branch_code=None,
    branch_id=None,
    tenant_id=None,
    max_attempts=50,
):
    """
    Generate a unique number and create the record via save_func().
    Retries on unique-constraint violation to handle concurrent requests.
    """

    for attempt in range(max_attempts):
        number = generate_number(
            prefix=prefix,
            model=model,
            field_name=field_name,
            date_format=date_format,
            branch_code=branch_code,
            branch_id=branch_id,
            tenant_id=tenant_id,
        )
        try:
            return save_func(number)
        except IntegrityError:
            # Transaction is aborted; the session is already in a failed state.
            # Explicit rollback is not needed and would violate grimoire rules.
            # Exponential backoff with more jitter to spread out retries.
            # Base delay: 10ms, doubling each attempt, plus random 0-100ms jitter.
            base_delay = 0.01 * (2**attempt)
            jitter = random.uniform(0, 0.1)  # nosec B311
            delay = base_delay + jitter
            # Cap at 5 seconds to avoid excessive delays
            delay = min(delay, 5.0)
            time.sleep(delay)
            logger.debug("Number collision for %r; retrying (%s)", number, max_attempts, exc_info=True)
            continue
    raise RuntimeError(f"Could not generate unique number after {max_attempts} attempts")


def get_next_number(prefix, model_class, number_field="number", branch_code=None, branch_id=None):
    year = datetime.now().strftime("%Y")
    resolved_branch_code = _resolve_branch_code(branch_code=branch_code, branch_id=branch_id)
    pattern = _build_number_pattern(prefix, resolved_branch_code, year)

    last_record = (
        db.session.query(model_class)
        .filter(getattr(model_class, number_field).like(pattern))
        .order_by(getattr(model_class, number_field).desc())
        .first()
    )

    last_num = _parse_sequence_suffix(getattr(last_record, number_field)) if last_record else None
    next_num = (last_num + 1) if last_num is not None else 1

    if resolved_branch_code:
        return f"{prefix}-{resolved_branch_code}-{year}-{next_num:04d}"
    return f"{prefix}-{year}-{next_num:04d}"


def calculate_discount(amount, discount_percent):
    """Calculate discount amount from percentage"""
    amount = Decimal(str(amount))
    discount_percent = Decimal(str(discount_percent))
    return (amount * discount_percent / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calculate_vat(amount, vat_rate):
    """Calculate VAT/Tax amount from rate"""
    amount = Decimal(str(amount))
    vat_rate = Decimal(str(vat_rate))
    return (amount * vat_rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _resolve_format_currency_settings():
    settings_currency = None
    settings_symbol = None
    settings_position = None
    settings_decimals = None
    try:
        from models.system_settings import SystemSettings

        settings = SystemSettings.get_current()
        settings_currency = (getattr(settings, "default_currency", None) or "").strip() or None
        settings_symbol = (getattr(settings, "currency_symbol", None) or "").strip() or None
        settings_position = (getattr(settings, "currency_position", None) or "").strip() or None
        settings_decimals = getattr(settings, "decimal_places", None)
    except Exception:
        logger.debug("Failed to load currency format settings from SystemSettings", exc_info=True)
    tenant_currency = None
    try:
        from models.tenant import Tenant

        tenant = Tenant.get_current()
        if tenant:
            tenant_currency = tenant.get_base_currency
    except Exception:
        logger.debug("Failed to load tenant default currency for formatting", exc_info=True)
    # The tenant's own currency wins over the platform-wide SystemSettings
    # value: a tenant that bills in AED must not have every amount formatted in
    # the platform default (ILS). The system symbol belongs to the system
    # currency, so it is dropped when the two disagree.
    if tenant_currency and tenant_currency != settings_currency:
        settings_currency = tenant_currency
        settings_symbol = None
    elif tenant_currency:
        settings_currency = settings_currency or tenant_currency
    return settings_currency, settings_symbol, settings_position, settings_decimals


def format_currency(amount, currency=None, lang=None):
    if not amount:
        amount = Decimal("0")

    try:
        if isinstance(amount, int | float):
            amount = Decimal(str(amount))

        settings_currency, settings_symbol, settings_position, settings_decimals = _resolve_format_currency_settings()

        from utils.currency_utils import (
            get_currency_symbol,
            get_system_default_currency,
        )

        if lang is None:
            from utils.i18n import get_current_language

            lang = get_current_language()

        currency = (currency or settings_currency or get_system_default_currency()).upper()
        decimals = settings_decimals if isinstance(settings_decimals, int) and settings_decimals >= 0 else 2
        formatted = f"{amount:,.{decimals}f}"

        symbol = settings_symbol if settings_currency == currency and settings_symbol else get_currency_symbol(currency)
        position = settings_position if settings_currency == currency and settings_position else None
        if position not in ("before", "after"):
            position = "after" if lang == "ar" else "before"

        if position == "before":
            result = f"{symbol} {formatted}"
        else:
            result = f"{formatted} {symbol}"

        if lang == "ar":
            return f"\u2066{result}\u2069"
        return result

    except Exception:
        return str(amount)


def timeago(date):
    """Calculate time ago string.

    Uses the project translation helper (``utils.i18n.t``) instead of
    flask_babel.gettext so it resolves Arabic correctly even without an
    active request context (CLI scripts, background jobs, unit tests).
    """
    from utils.i18n import t

    if not date:
        return ""

    try:
        now = datetime.now(UTC)
        if date.tzinfo is None:
            if date.year < 1970:
                return ""
            date = date.replace(tzinfo=UTC)

        diff = now - date
        seconds = diff.total_seconds()

        if seconds < 60:
            return t("Just now")
        elif seconds < 3600:
            minutes = int(seconds // 60)
            return t("{n} minutes ago", n=minutes)
        elif seconds < 86400:
            hours = int(seconds // 3600)
            return t("{n} hours ago", n=hours)
        elif seconds < 604800:
            days = int(seconds // 86400)
            return t("{n} days ago", n=days)
        else:
            return date.strftime("%Y-%m-%d")

    except Exception:
        return str(date)


def create_audit_log(action, table_name=None, record_id=None, changes=None):
    from models import AuditLog

    # Ensure current_user is imported safely for scripts
    try:
        from flask_login import current_user
    except ImportError:
        current_user = None

    try:
        user_id = None
        if current_user:
            if (
                hasattr(current_user, "is_authenticated")
                and current_user.is_authenticated
                or hasattr(current_user, "id")
            ):
                user_id = current_user.id

        log = AuditLog(
            user_id=user_id,
            action=action,
            table_name=table_name,
            record_id=record_id,
            changes=changes,
            ip_address=request.remote_addr if request else None,
            user_agent=str(request.headers.get("User-Agent")) if request else None,
        )
        db.session.add(log)
        db.session.flush()
    except Exception as e:
        # Just log error but don't crash the app
        try:
            if current_app:
                current_app.logger.error(f"Failed to create audit log: {e}")
            else:
                print(f"Failed to create audit log: {e}")
        except Exception:
            logger.debug("Failed to write audit log to stderr/file", exc_info=True)


def allowed_file(filename, allowed_extensions=None):
    if not filename:
        return False

    if allowed_extensions is None:
        config_extensions = current_app.config.get("ALLOWED_UPLOAD_EXTENSIONS", {})
        if "all" in config_extensions:
            allowed_extensions = config_extensions["all"]
        else:
            allowed_extensions = set()
            for ext_set in config_extensions.values():
                if isinstance(ext_set, set):
                    allowed_extensions.update(ext_set)

    if "." not in filename:
        return False
    ext = filename.rsplit(".", 1)[1].lower()
    # Accept both "png" and ".png". Callers in routes/warehouse.py and
    # routes/store.py pass the undotted form, which never matched the dotted
    # form below - so every product-image and store-logo upload was rejected
    # with "File type not allowed" and returned 400.
    # Normalise the allowlist too, so {".PNG"} and {"png"} behave the same.
    normalised = {str(e).lstrip(".").lower() for e in allowed_extensions}
    return ext in normalised


def save_uploaded_file(file, upload_folder="uploads", allowed_extensions=None):
    """حفظ ملف مرفوع مع فحوصات أمان"""
    if not file or not file.filename:
        return None

    if not allowed_file(file.filename, allowed_extensions):
        raise ValueError("File type not allowed")

    MAX_FILE_SIZE = 5 * 1024 * 1024
    file.seek(0, os.SEEK_END)
    file_length = file.tell()
    file.seek(0)

    if file_length > MAX_FILE_SIZE:
        raise ValueError("File size exceeds limit (5MB)")

    file_header = file.read(512)
    file.seek(0)

    if file_header.startswith(b"MZ") or file_header.startswith(b"\x7fELF"):
        raise ValueError("Executable files are not allowed")

    # The MZ/ELF check above only covers two executable families. The extension
    # allowlist is not a content check, so a .png containing HTML is served back
    # as text and executes as stored XSS. Verify the bytes actually match the
    # declared type before anything is written to disk.
    validate_file_signature(file.filename or "", file_header)

    filename = secure_filename(file.filename)
    name, ext = os.path.splitext(filename)
    unique_filename = f"{name}_{uuid.uuid4().hex[:8]}{ext}"

    # The upload tree lives on the persistent root when one is configured
    # (config.UPLOAD_ROOT) - on an ephemeral application image every uploaded
    # file used to vanish on the next redeploy. The relative layout is
    # unchanged, so the stored path and the /static/... URL stay the same.
    upload_root = str(current_app.config.get("UPLOAD_ROOT") or current_app.static_folder)
    full_upload_folder = os.path.join(upload_root, upload_folder)
    os.makedirs(full_upload_folder, exist_ok=True)

    filepath = os.path.join(full_upload_folder, unique_filename)
    file.save(filepath)

    current_app.logger.info(f"File uploaded: {unique_filename} ({file_length} bytes)")

    return os.path.join(upload_folder, unique_filename).replace("\\", "/")


def format_time(datetime_obj, fmt="%H:%M"):
    if datetime_obj is None:
        return ""
    if hasattr(datetime_obj, "strftime"):
        return datetime_obj.strftime(fmt)
    return str(datetime_obj)


def format_datetime(datetime_obj, fmt="%Y-%m-%d %H:%M"):
    if datetime_obj is None:
        return ""
    if hasattr(datetime_obj, "strftime"):
        return datetime_obj.strftime(fmt)
    return str(datetime_obj)


def format_date(date_obj, fmt="%Y-%m-%d"):
    """Format a date object to string."""
    if date_obj is None:
        return ""
    if hasattr(date_obj, "strftime"):
        return date_obj.strftime(fmt)
    return str(date_obj)


def format_number(value, decimals=2):
    """Format a number with thousand separators."""
    if value is None:
        return "0"
    try:
        return f"{float(value):,.{decimals}f}"
    except (ValueError, TypeError):
        return "0"


def convert_currency(amount, from_currency, to_currency=None):
    from services.currency_service import CurrencyService

    if to_currency is None:
        try:
            from models import Tenant

            tenant = Tenant.get_current()
            to_currency = tenant.default_currency if tenant else "AED"
        except Exception:
            to_currency = "AED"

    if from_currency == to_currency:
        return amount

    rate = CurrencyService.get_exchange_rate(from_currency, to_currency)
    return amount * Decimal(str(rate))


def generate_sku():
    return f"SKU-{uuid.uuid4().hex[:8].upper()}"


def generate_barcode():
    return f"{datetime.now().strftime('%Y%m%d')}{uuid.uuid4().hex[:6].upper()}"
