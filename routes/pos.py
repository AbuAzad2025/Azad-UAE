import contextlib
import json
import os as _os
import queue as _queue
import re
import threading
import time
from datetime import UTC
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import cast

import requests
from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import gettext
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import Customer, PosOrderType, PosPrinter, PosSession, Product
from models.enums import PermissionEnum
from models.pos_shift import PosShift
from models.tenant import Tenant
from services.idempotency_service import (
    IdempotencyHashMismatchError,
    IdempotencyInFlightError,
    IdempotencyService,
    hash_request_payload,
)
from services.logging_core import LoggingCore
from services.pos_cart_service import PosCartConflictError, PosCartService
from services.pos_cash_service import PosCashMovementService
from services.pos_checkout_service import PosCheckoutError, PosCheckoutService
from services.pos_override_service import PosOverrideError, PosOverrideService
from services.pos_rma_service import PosRmaService
from services.promotion_service import PromotionService
from utils import sse_backplane
from utils.api_response import error_response, success_response
from utils.branching import (
    get_accessible_warehouses,
    get_active_branch_id,
)
from utils.db_safety import atomic_transaction
from utils.decorators import branch_scope_id, permission_required
from utils.error_messages import ErrorCategory, ErrorMessages, refuse
from utils.logger import log_hardware, log_security
from utils.pos_checkout_helpers import _pos_standard_price, _promotion_evaluation_json
from utils.pos_features import pos_feature_enabled
from utils.pos_helpers import (
    build_cfd_order_payload,
    build_print_tickets,
    close_pos_session,
    compute_fast_cash_options,
    create_pos_session,
    create_pos_shift,
    get_active_session,
    get_active_session_locked,
    get_paused_session,
    get_paused_session_locked,
    get_pos_walkin_customer,
    lookup_pos_product_exact,
    merge_checkout_lines,
    parse_scale_barcode,
    payment_amount_base,
    require_active_session,  # noqa: F401 (patched in tests)
    safe_decimal,
    search_pos_products,
    serialize_pos_product,
    snapshot_pos_products,
)
from utils.pos_security import (
    OVERRIDE_TOKEN_TTL_SECONDS,
    can_view_pos_expected,
    issue_customer_display_token,
    issue_pos_session_token,
    log_pos_fraud_signal,
    sign_override_token,
    verify_customer_display_token,
    verify_pos_session_token,
)
from utils.structured_logging import log_mutation
from utils.tenant_limits import TenantLimitError
from utils.tenanting import get_active_tenant_id, tenant_get, tenant_query

pos_bp = Blueprint("pos", __name__, url_prefix="/pos")


# ─── Phase 3 — session tokens, blind-close visibility, override plumbing ───


def _extract_session_token(payload=None):
    token = request.headers.get("X-POS-Session-Token")
    if not token and isinstance(payload, dict):
        token = payload.get("session_token")
    if not token:
        token = request.args.get("session_token")
    return token


def _require_session_token(session, payload=None):
    """403 when a terminal-bound session is mutated without its HMAC token.

    Sessions without a ``terminal_id`` are legacy/unbound and skip the check.
    """
    if not getattr(session, "terminal_id", None):
        return None
    token = _extract_session_token(payload)
    if not token or not verify_pos_session_token(session, token):
        return error_response(message=gettext("رمز أمان الجلسة غير صالح أو مفقود."), status_code=403)
    return None


def _require_active_session_guard():
    """Return (session, None) if an active or paused session exists.

    Returns (None, error_response) if no session, with the paused-session
    special-case taking priority (409 instead of 403).
    """
    session = get_active_session(current_user)
    if not session:
        paused = get_paused_session(current_user)
        if paused:
            return None, _paused_session_error_response()
        return None, error_response(
            message=gettext("لا توجد جلسة كاشير مفتوحة. يرجى فتح جلسة أولاً."),
            status_code=403,
        )
    return session, None


def _can_view_expected() -> bool:
    return can_view_pos_expected(current_user)


# ─── Phase 4 — SaaS sub-feature gating + offline-first idempotency ───


def _current_tenant():
    tid = get_active_tenant_id(current_user)
    if not tid:
        return None
    return db.session.get(Tenant, int(tid))


def _pos_feature_denied(feature: str):
    """Clean JSON 403 when the active tenant lacks a POS sub-feature.

    Resolution: explicit per-tenant column first; NULL inherits the plan
    default (basic = core checkout only, pro/enterprise = full POS surface).
    """
    tenant = _current_tenant()
    if tenant is None:
        return None
    if pos_feature_enabled(tenant, feature):
        return None
    return error_response(
        message=gettext(f'ميزة "{feature}" غير مفعلة لخطة اشتراكك الحالية.'),
        status_code=403,
        meta={"feature": feature},
    )


def _extract_idempotency_key(payload=None):
    key = request.headers.get("Idempotency-Key")
    if not key and isinstance(payload, dict):
        key = payload.get("idempotency_key")
    return (key or "").strip() or None


def _require_json_payload():
    """Return (payload, None) if valid JSON, or (None, error_response) otherwise.

    Enforces Content-Type: application/json (415) and non-null JSON body (400).
    """
    if not request.is_json:
        return None, error_response(
            message=gettext("Content-Type يجب أن يكون application/json."),
            status_code=415,
        )
    payload = request.get_json(silent=True)
    if payload is None:
        return None, error_response(
            message=gettext("بيانات غير صالحة."),
            status_code=400,
        )
    return payload, None


def _idempotent_begin(endpoint: str, payload, key):
    """Begin an idempotent execution inside the caller's transaction.

    Returns ``(record, stored, error)`` — exactly one of the three is set:
    ``record`` to complete after the business write, ``stored`` as a replayed
    ``(body, status)`` response, or ``error`` as a ready ``(response, code)``.
    """
    tid = get_active_tenant_id(current_user)
    request_hash = hash_request_payload({k: v for k, v in (payload or {}).items() if k != "idempotency_key"})
    try:
        record, stored = IdempotencyService.begin(
            tenant_id=int(tid or 0),
            endpoint=endpoint,
            key=key,
            user_id=getattr(current_user, "id", None),
            request_hash=request_hash,
        )
    except IdempotencyInFlightError:
        return (
            None,
            None,
            error_response(message=gettext("طلب مكرر قيد المعالجة حالياً. أعد المحاولة بعد لحظات."), status_code=409),
        )
    except IdempotencyHashMismatchError:
        return (
            None,
            None,
            error_response(message=gettext("مفتاح عدم التكرار استُخدم مع بيانات مختلفة."), status_code=422),
        )
    if stored is not None:
        body, status = stored
        return None, (body, status), None
    return record, None, None


def _idempotency_conflict_response():
    return error_response(
        message=gettext("طلب مكرر قيد المعالجة حالياً. أعد المحاولة بعد لحظات."),
        status_code=409,
    )


def _idempotent_replay_only(endpoint: str, payload, key):
    """Read-only idempotency replay that runs BEFORE any resource guard.

    After a session close succeeds the session is gone, so a guard such as
    ``_get_closable_session`` would return 404 before ``_idempotent_begin``
    could replay the stored response. This lookup returns the stored response
    (or a 409/422 conflict) without creating or mutating any ledger row.
    """
    tid = get_active_tenant_id(current_user)
    request_hash = hash_request_payload({k: v for k, v in (payload or {}).items() if k != "idempotency_key"})
    try:
        stored = IdempotencyService.replay_if_completed(
            tenant_id=int(tid or 0),
            endpoint=endpoint,
            key=key,
            request_hash=request_hash,
        )
    except IdempotencyInFlightError:
        return _idempotency_conflict_response()
    except IdempotencyHashMismatchError:
        return error_response(
            message=gettext("مفتاح عدم التكرار استُخدم مع بيانات مختلفة."),
            status_code=422,
        )
    if stored is not None:
        body, status = stored
        replay_data = {k: v for k, v in body.items() if k != "success"}
        return success_response(data=replay_data, meta={"idempotent_replay": True}, status_code=status)
    return None


def _session_report_payload(session, include_sensitive: bool):
    """Blind-close serialization: expected/difference/tender totals are only
    present for roles with expected-balance visibility."""
    data = {
        "id": session.id,
        "number": session.session_number,
        "user_id": session.user_id,
        "branch_id": session.branch_id,
        "opened_at": session.opened_at.isoformat() if session.opened_at else None,
        "closed_at": (session.closed_at.isoformat() if session.closed_at else None),
        "opening_balance": float(session.opening_balance_cash or 0),
        "closing_balance": (
            float(session.closing_balance_cash or 0) if session.closing_balance_cash is not None else None
        ),
        "duration_minutes": session.duration_minutes,
        "status": session.status,
        "terminal_id": session.terminal_id,
        "notes": session.notes or "",
    }
    if include_sensitive:
        data.update(
            {
                "expected_balance": (
                    float(session.expected_balance or 0) if session.expected_balance is not None else None
                ),
                "difference": (float(session.difference or 0) if session.difference is not None else None),
                "total_sales": float(session.total_sales or 0),
                "total_cash_sales": float(session.total_cash_sales or 0),
                "total_card_sales": float(session.total_card_sales or 0),
                "total_change_given": float(session.total_change_given or 0),
                "total_cash_refunds": float(getattr(session, "total_cash_refunds", None) or 0),
                "total_pay_ins": float(session.total_pay_ins or 0),
                "total_pay_outs": float(session.total_pay_outs or 0),
            }
        )
    return data


def _get_closable_session_locked(user):
    """Open session with SELECT FOR UPDATE, falling back to paused session with lock (both closable)."""
    try:
        return get_active_session_locked(user)
    except ValueError:
        return get_paused_session_locked(user)


def _paused_session_error_response():
    return error_response(message=gettext("الجلسة موقوفة مؤقتاً. يرجى استئناف الجلسة قبل المتابعة."), status_code=409)


def _pos_register_context():
    from services.industry_service import get_pos_profile
    from utils.currency_utils import get_currency_symbol, resolve_default_currency
    from utils.tax_settings import get_prices_include_vat
    from utils.tenant_branding import resolve_tenant_branding

    warehouses = [
        w for w in get_accessible_warehouses(current_user) if w.is_active and w.warehouse_type != w.TYPE_ONLINE
    ]
    tenant = Tenant.get_current(user=current_user)
    tenant_default_currency = resolve_default_currency(tenant) if tenant else "ILS"
    # Symbol for display (e.g. AED -> د.إ), code is kept in tenant_default_currency
    try:
        symbol = get_currency_symbol(tenant_default_currency) or tenant_default_currency or "ILS"
    except Exception:
        symbol = tenant_default_currency or "ILS"
    branch_id = get_active_branch_id()
    # Header identity used by the register template. All read-only data.
    from utils.branching import get_active_branch

    branch = get_active_branch(current_user)
    branch_name = branch.name if branch else ((tenant.name_ar or tenant.name) if tenant else "")
    invoice_preview = invoice_number = ""
    try:
        from services.document_sequence_service import DocumentSequenceService

        tid = get_active_tenant_id(current_user)
        if tid:
            invoice_number = DocumentSequenceService.preview(tid, "sale")
            invoice_preview = f"INV-{str(invoice_number).rsplit('-', 1)[-1]}"
    except Exception as exc:
        # A missing sequence row must never block the register from opening.
        current_app.logger.debug("POS invoice preview unavailable: %s", exc)
    return {
        "branch_name": branch_name,
        "invoice_preview": invoice_preview,
        "warehouses": warehouses,
        "tenant_default_currency": tenant_default_currency,
        "currency_symbol": symbol,
        "prices_include_vat": get_prices_include_vat(
            tenant_id=get_active_tenant_id(current_user),
            branch_id=branch_id,
        ),
        "pos_config": (
            {
                **get_pos_profile(tenant),
                # Let the register hide SaaS-gated actions instead of showing
                # buttons that the server would refuse with a 403.
                "enable_pos_returns": pos_feature_enabled(tenant, "pos_returns"),
                "enable_pos_shifts": pos_feature_enabled(tenant, "pos_shifts"),
                "enable_pos_promotions": pos_feature_enabled(tenant, "pos_promotions"),
                "tenant_logo_url": (
                    resolve_tenant_branding(tenant.id).get("logo_url", "")
                    if isinstance(getattr(tenant, "id", None), int) and tenant.id > 0
                    else ""
                ),
            }
            if tenant
            else {
                "business_type": "general",
                "mode": "retail",
                "enable_tables": False,
                "enable_hold": True,
                "enable_kds": True,
                "enable_pos_returns": False,
                "enable_pos_shifts": False,
                "tenant_logo_url": "",
            }
        ),
    }


@pos_bp.before_request
def _require_pos_enabled():
    from services.pos_write_service import PosWriteService

    global_setting = PosWriteService.latest_system_settings()
    if global_setting and not global_setting.enable_pos:
        if request.is_json or request.path.startswith("/pos/api/"):
            return error_response(message=gettext("POS غير مفعل على مستوى النظام."), status_code=403)
        return render_template("pos/disabled.html", reason="system"), 403
    tid = get_active_tenant_id(current_user)
    if tid:
        tenant = db.session.get(Tenant, tid)
        if tenant and not tenant.enable_pos:
            if request.is_json or request.path.startswith("/pos/api/"):
                return error_response(message=gettext("POS غير مفعل لهذه الشركة."), status_code=403)
            return render_template("pos/disabled.html", reason="tenant"), 403
    return None


@pos_bp.route("/")
@login_required
@permission_required("manage_sales")
def index():
    return render_template("pos/index.html", **_pos_register_context())


@pos_bp.route("/grid")
@login_required
@permission_required("manage_sales")
def grid():
    # grid terminal removed - unified single POS screen
    return redirect(url_for("pos.index"))


@pos_bp.route("/held-carts")
@login_required
@permission_required("manage_sales")
def held_carts():
    """Dedicated page for viewing and managing parked (held) carts."""
    session = get_active_session(current_user)
    carts = PosCartService.list_carts(user=current_user, session=session, limit=50)
    return render_template("pos/held_carts.html", carts=[c.to_summary_dict() for c in carts])


@pos_bp.route("/api/order-types")
@login_required
@permission_required("manage_sales")
def api_order_types():
    """Return the tenant's configured, active POS order types."""
    tid = get_active_tenant_id(current_user)
    if not tid:
        return error_response(message=gettext("لا يوجد فرع/شركة نشطة"), status_code=400)
    types = PosOrderType.for_tenant(tid, active_only=True)
    default = PosOrderType.default_for_tenant(tid)
    return success_response(
        data={
            "order_types": [t.to_dict() for t in types],
            "default_code": default.code if default else None,
        }
    )


@pos_bp.route("/settings/order-types", methods=["GET", "POST"])
@login_required
@permission_required("manage_sales")
def order_type_settings():
    """Per-company configuration of POS order types (replaces hard-coded restaurant types)."""
    tid = get_active_tenant_id(current_user)
    if not tid:
        flash(gettext("لا يوجد فرع/شركة نشطة."), "warning")
        return redirect(url_for("main.dashboard"))

    if request.method == "POST":
        action = request.form.get("action") or ""
        try:
            with atomic_transaction("pos_order_type_settings"):
                if action == "create":
                    code = (request.form.get("code") or "").strip()
                    if not code:
                        raise ValueError(gettext("يرجى إدخال رمز النوع (code)."))
                    from services.pos_write_service import PosWriteService

                    PosWriteService.create_order_type(
                        tenant_id=tid,
                        code=code,
                        name_ar=request.form.get("name_ar", ""),
                        name_en=request.form.get("name_en", ""),
                        is_active=request.form.get("is_active") == "on",
                        sort_order=int(request.form.get("sort_order") or 0),
                        is_default=request.form.get("is_default") == "on",
                        kds_enabled=request.form.get("kds_enabled") == "on",
                    )
                    flash(gettext("تمت إضافة نوع الطلب."), "success")
                elif action == "edit":
                    ot = db.session.get(PosOrderType, int(request.form.get("ot_id") or 0))
                    if not ot or ot.tenant_id != tid:
                        raise ValueError(gettext("نوع الطلب غير موجود."))
                    ot.name_ar = (request.form.get("name_ar") or "").strip() or ot.code
                    ot.name_en = (request.form.get("name_en") or "").strip() or None
                    ot.is_active = request.form.get("is_active") == "on"
                    ot.sort_order = int(request.form.get("sort_order") or 0)
                    ot.kds_enabled = request.form.get("kds_enabled") == "on"
                    ot.is_default = request.form.get("is_default") == "on"
                    flash(gettext("تم تحديث نوع الطلب."), "success")
                elif action == "toggle":
                    ot = db.session.get(PosOrderType, int(request.form.get("ot_id") or 0))
                    if not ot or ot.tenant_id != tid:
                        raise ValueError(gettext("نوع الطلب غير موجود."))
                    ot.is_active = not ot.is_active
                    flash(gettext("تم تحديث حالة نوع الطلب."), "success")
                elif action == "set_default":
                    ot = db.session.get(PosOrderType, int(request.form.get("ot_id") or 0))
                    if not ot or ot.tenant_id != tid:
                        raise ValueError(gettext("نوع الطلب غير موجود."))
                    for o in PosOrderType.for_tenant(tid, active_only=False):
                        o.is_default = o.id == ot.id
                    flash(gettext("تم تعيين النوع الافتراضي."), "success")
                elif action == "delete":
                    ot = db.session.get(PosOrderType, int(request.form.get("ot_id") or 0))
                    if not ot or ot.tenant_id != tid:
                        raise ValueError(gettext("نوع الطلب غير موجود."))
                    if ot.is_default:
                        raise ValueError(gettext("لا يمكن حذف النوع الافتراضي."))
                    from services.pos_write_service import PosWriteService

                    PosWriteService.delete_order_type(ot)
                    flash(gettext("تم حذف نوع الطلب."), "success")
                else:
                    raise ValueError(gettext("إجراء غير معروف."))
        except ValueError as exc:
            refuse(exc, context="pos order type settings", category=ErrorCategory.BUSINESS)
        except Exception as exc:
            refuse(exc, context="pos order type settings")
        return redirect(url_for("pos.order_type_settings"))

    types = PosOrderType.for_tenant(tid, active_only=False)
    return render_template("pos/order_types.html", types=types)


def _parse_category_ids(raw: str) -> list[int]:
    """Comma-separated category ids from the printers form."""
    ids = []
    for chunk in (raw or "").replace(";", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            ids.append(int(chunk))
        except ValueError:
            raise ValueError(gettext("معرّفات الفئات يجب أن تكون أرقاماً مفصولة بفواصل."))
    return ids


@pos_bp.route("/settings/printers", methods=["GET", "POST"])
@login_required
@permission_required("manage_sales")
def printer_settings():
    """Per-company POS printer registry (roles + connections + routing)."""
    tid = get_active_tenant_id(current_user)
    if not tid:
        flash(gettext("لا يوجد فرع/شركة نشطة."), "warning")
        return redirect(url_for("main.dashboard"))

    if request.method == "POST":
        action = request.form.get("action") or ""
        try:
            with atomic_transaction("pos_printer_settings"):
                if action == "create":
                    name = (request.form.get("name") or "").strip()
                    if not name:
                        raise ValueError(gettext("يرجى إدخال اسم الطابعة."))
                    role = (request.form.get("role") or "customer").strip()
                    if role not in PosPrinter.ROLES:
                        raise ValueError(gettext("دور الطابعة غير معروف."))
                    conn = (request.form.get("connection_type") or "agent_network").strip()
                    if conn not in PosPrinter.CONNECTION_TYPES:
                        raise ValueError(gettext("نوع الاتصال غير معروف."))
                    from services.pos_write_service import PosWriteService

                    PosWriteService.create_printer(
                        tenant_id=tid,
                        name=name,
                        role=role,
                        connection_type=conn,
                        host=(request.form.get("host") or "").strip() or None,
                        port=int(request.form.get("port") or 0) or None,
                        serial_port=(request.form.get("serial_port") or "").strip() or None,
                        baud_rate=int(request.form.get("baud_rate") or 0) or None,
                        encoding=(request.form.get("encoding") or "cp864").strip() or "cp864",
                        category_ids=_parse_category_ids(request.form.get("category_ids") or ""),
                        is_active=request.form.get("is_active") == "on",
                        sort_order=int(request.form.get("sort_order") or 0),
                    )
                    flash(gettext("تمت إضافة الطابعة."), "success")
                elif action == "edit":
                    printer = db.session.get(PosPrinter, int(request.form.get("printer_id") or 0))
                    if not printer or printer.tenant_id != tid:
                        raise ValueError(gettext("الطابعة غير موجودة."))
                    printer.name = (request.form.get("name") or "").strip() or printer.name
                    printer.host = (request.form.get("host") or "").strip() or None
                    printer.port = int(request.form.get("port") or 0) or None
                    printer.serial_port = (request.form.get("serial_port") or "").strip() or None
                    printer.baud_rate = int(request.form.get("baud_rate") or 0) or None
                    printer.encoding = (request.form.get("encoding") or "cp864").strip() or "cp864"
                    printer.category_ids = _parse_category_ids(request.form.get("category_ids") or "")
                    printer.is_active = request.form.get("is_active") == "on"
                    printer.sort_order = int(request.form.get("sort_order") or 0)
                    flash(gettext("تم تحديث الطابعة."), "success")
                elif action == "toggle":
                    printer = db.session.get(PosPrinter, int(request.form.get("printer_id") or 0))
                    if not printer or printer.tenant_id != tid:
                        raise ValueError(gettext("الطابعة غير موجودة."))
                    printer.is_active = not printer.is_active
                    flash(gettext("تم تحديث حالة الطابعة."), "success")
                elif action == "delete":
                    printer = db.session.get(PosPrinter, int(request.form.get("printer_id") or 0))
                    if not printer or printer.tenant_id != tid:
                        raise ValueError(gettext("الطابعة غير موجودة."))
                    from services.pos_write_service import PosWriteService

                    PosWriteService.delete_printer(printer)
                    flash(gettext("تم حذف الطابعة."), "success")
                else:
                    raise ValueError(gettext("إجراء غير معروف."))
        except ValueError as exc:
            refuse(exc, context="pos printer settings", category=ErrorCategory.BUSINESS)
        except Exception as exc:
            refuse(exc, context="pos printer settings")
        return redirect(url_for("pos.printer_settings"))

    printers = PosPrinter.for_tenant(tid, active_only=False)
    return render_template(
        "pos/printers.html",
        printers=printers,
        roles=PosPrinter.ROLES,
        connection_types=PosPrinter.CONNECTION_TYPES,
    )


@pos_bp.route("/api/categories")
@login_required
@permission_required("manage_sales")
def api_categories():
    from models import ProductCategory

    query = tenant_query(ProductCategory).filter_by(is_active=True)
    cats = query.order_by(ProductCategory.sort_order, ProductCategory.name).all()
    return success_response(data=[{"id": c.id, "name": c.name, "name_ar": c.name_ar} for c in cats])


@pos_bp.route("/api/products")
@login_required
@permission_required("manage_sales")
def api_products():
    q = (request.args.get("q") or "").strip()
    per_page = request.args.get("per_page", 20, type=int)
    warehouse_id = request.args.get("warehouse_id", type=int)
    category_id = request.args.get("category_id", type=int)

    try:
        products, stock_map, _ = search_pos_products(
            q,
            user=current_user,
            warehouse_id=warehouse_id,
            per_page=per_page,
            category_id=category_id,
        )
    except Exception as exc:
        current_app.logger.error("POS api_products failed: %s", exc, exc_info=True)
        return error_response(message=gettext("تعذر تحميل المنتجات. حاول مرة أخرى."), status_code=500)
    # Visible-products scoping can hide products when a cashier's branch has no
    # stock movements yet (new warehouse). For the initial grid (no query, no
    # category) we fall back to tenant-scoped active products so the grid is
    # never permanently empty for a valid catalog.
    if not products and not q and not category_id:
        try:
            from models import Product

            fallback = (
                tenant_query(Product)
                .filter_by(is_active=True)
                .order_by(Product.name)
                .limit(max(1, min(int(per_page or 20), 50)))
                .all()
            )
            if fallback:
                products = fallback
                # Rebuild a minimal stock map for fallback products
                try:
                    from utils.branching import get_accessible_warehouse_ids, get_branch_stock_map

                    wh_ids = get_accessible_warehouse_ids(current_user)
                    if warehouse_id:
                        wh_ids = [warehouse_id]
                    stock_map = (
                        get_branch_stock_map(product_ids=[p.id for p in products], warehouse_ids=wh_ids)
                        if wh_ids
                        else {}
                    )
                except Exception as inner_exc:  # noqa: S110
                    current_app.logger.debug("POS fallback stock map failed: %s", inner_exc)
                    stock_map = {}
        except Exception as exc:  # noqa: S110
            current_app.logger.debug("POS fallback products failed: %s", exc)
    results = [serialize_pos_product(p, stock_map, warehouse_id=warehouse_id) for p in products]
    return success_response(data=results)


@pos_bp.route("/api/catalog/snapshot")
@login_required
@permission_required("manage_sales")
def api_catalog_snapshot():
    """Active-product snapshot for offline catalog hydration (IndexedDB)."""
    warehouse_id = request.args.get("warehouse_id", type=int)
    products, stock_map = snapshot_pos_products(user=current_user, warehouse_id=warehouse_id)
    results = [serialize_pos_product(p, stock_map, warehouse_id=warehouse_id) for p in products]
    return success_response(data={"count": len(results), "products": results})


@pos_bp.route("/api/product")
@login_required
@permission_required("manage_sales")
def api_product_lookup():
    """Exact barcode/SKU lookup — JSON 404 when not found."""
    code = (request.args.get("code") or request.args.get("barcode") or "").strip()
    if not code:
        return error_response(message=gettext("رمز المنتج مطلوب."), status_code=400)

    warehouse_id = request.args.get("warehouse_id", type=int)
    product, stock_map = lookup_pos_product_exact(
        code,
        user=current_user,
        warehouse_id=warehouse_id,
    )
    if not product:
        return error_response(message=gettext("المنتج غير موجود."), status_code=404)

    payload = serialize_pos_product(product, stock_map, warehouse_id=warehouse_id)
    payload["success"] = True
    scale_info = parse_scale_barcode(code)
    if scale_info and scale_info["weight_kg"] > 0:
        payload["is_scale_item"] = True
        payload["scale_weight_kg"] = float(scale_info["weight_kg"])
    if not product.is_active:
        payload["warning"] = gettext("المنتج غير نشط.")
    elif payload.get("is_out_of_stock"):
        payload["warning"] = gettext("لا يوجد مخزون في المستودع المحدد.")
    return success_response(data=payload)


@pos_bp.route("/api/customers")
@login_required
@permission_required("manage_sales")
def api_customers():
    q = (request.args.get("q") or "").strip()
    per_page = request.args.get("per_page", 20, type=int)
    per_page = max(1, min(per_page, 50))

    query = tenant_query(Customer).filter_by(is_active=True)
    if q:
        like = f"%{q}%"
        query = query.filter(
            db.or_(
                Customer.name.ilike(like),
                Customer.name_ar.ilike(like),
                Customer.phone.ilike(like),
            )
        )

    customers = query.order_by(Customer.name).limit(per_page).all()
    results = []
    for c in customers:
        phone = (c.phone or "").strip()
        label = c.name
        if phone:
            label = f"{label} - {phone}"
        results.append(
            {
                "id": c.id,
                "name": c.name,
                "phone": c.phone,
                "customer_type": c.customer_type,
                "text": label,
            }
        )
    return success_response(data=results)


@pos_bp.route("/api/customers/create", methods=["POST"])
@login_required
@permission_required("manage_sales")
def api_create_quick_customer():
    """Create a lightweight customer from the POS screen (tenant-scoped)."""
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return error_response(message=gettext("الاسم مطلوب."), status_code=400)

    customer_type = str(data.get("customer_type") or "regular").strip() or "regular"
    if customer_type not in {"regular", "merchant", "partner"}:
        return error_response(message=gettext("نوع الزبون غير صالح."), status_code=400)

    email = str(data.get("email") or "").strip() or None
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return error_response(message=gettext("البريد الإلكتروني غير صحيح."), status_code=400)

    try:
        from services.customer_service import CustomerService
        from utils.currency_utils import resolve_default_currency
        from utils.field_validators import (
            FieldValidationError,
            normalize_phone_optional,
            validate_currency_code,
        )
        from utils.tenant_limits import TenantLimitError, check_customers_limit

        try:
            check_customers_limit()
        except TenantLimitError as exc:
            return error_response(message=str(exc), status_code=403)

        raw_currency = str(data.get("preferred_currency") or "").strip()
        try:
            currency = validate_currency_code(raw_currency or resolve_default_currency())
            phone = normalize_phone_optional(str(data.get("phone") or ""))
        except FieldValidationError as exc:
            return error_response(message=str(exc), status_code=400)

        tenant_id = get_active_tenant_id(current_user)
        with atomic_transaction("pos_quick_customer_create"):
            customer = CustomerService.create_customer(
                name=name,
                name_ar=str(data.get("name_ar") or "").strip() or None,
                customer_type=customer_type,
                phone=phone,
                email=email,
                address=str(data.get("address") or "").strip() or None,
                tax_number=str(data.get("tax_number") or "").strip() or None,
                preferred_currency=currency,
                notes=str(data.get("notes") or "").strip() or None,
                tenant_id=tenant_id,
            )
            db.session.flush()
            LoggingCore.log_audit("create", "customers", customer.id)
        phone_label = (customer.phone or "").strip()
        label = customer.name + (f" - {phone_label}" if phone_label else "")
        return success_response(
            data={
                "id": customer.id,
                "name": customer.name,
                "name_ar": customer.name_ar,
                "phone": customer.phone,
                "email": customer.email,
                "customer_type": customer.customer_type,
                "preferred_currency": customer.preferred_currency,
                "text": label,
            },
            status_code=201,
        )
    except Exception as exc:
        current_app.logger.error("POS customer create failed: %s", exc, exc_info=True)
        return error_response(message=ErrorMessages.unexpected_error(), status_code=400)


@pos_bp.route("/api/stock/summary")
@login_required
@permission_required("manage_sales")
def api_stock_summary():
    """Tenant stock counters for the POS quick-info widget (read-only)."""
    try:
        from services.stock_service import StockService

        low = StockService.get_low_stock_products(user=current_user)
        out = StockService.get_out_of_stock_products(user=current_user)
        query = tenant_query(Product)
        total = query.count()
        return success_response(
            data={
                "available": max(0, total - len(low) - len(out)),
                "low": len(low),
                "out": len(out),
                "total": total,
            }
        )
    except Exception as exc:
        current_app.logger.error("POS stock summary failed: %s", exc, exc_info=True)
        return error_response(message=ErrorMessages.unexpected_error(), status_code=400)


@pos_bp.route("/api/walkin-customer")
@login_required
@permission_required("manage_sales")
def api_walkin_customer():
    """Quick / walk-in customer for POS (tenant-scoped)."""
    try:
        with atomic_transaction("pos_walkin_customer"):
            customer = get_pos_walkin_customer()
    except Exception as exc:
        current_app.logger.error("POS walk-in customer lookup failed: %s", exc, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=400,
        )

    return success_response(
        data={
            "id": customer.id,
            "name": customer.name,
            "text": customer.name,
            "customer_type": customer.customer_type,
            "is_walkin": True,
        }
    )


@pos_bp.route("/api/checkout", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_checkout():
    payload, payload_error = _require_json_payload()
    if payload_error:
        return payload_error

    idempotency_key = _extract_idempotency_key(payload)

    # Fetch session first - paused session check should come before shift check
    session, session_error = _require_active_session_guard()
    if session_error:
        return session_error

    shift = _get_active_shift(current_user)
    # Phase 4 — shifts are a pro-tier sub-feature. On the basic tier the POS
    # runs shiftless: core checkout stays available without an open shift.
    if not shift and _pos_feature_denied("pos_shifts") is None:
        return error_response(message=gettext("لا توجد وردية مفتوحة. يرجى فتح وردية أولاً."), status_code=403)

    tenant_id = get_active_tenant_id(current_user)
    branch_id = get_active_branch_id(current_user)
    promotions_enabled = _pos_feature_denied("pos_promotions") is None
    multi_tender_allowed = _pos_feature_denied("pos_multi_tender") is None

    try:
        with atomic_transaction("pos_checkout_flow"):
            # Fetch the session with SELECT FOR UPDATE INSIDE the transaction
            # to prevent race conditions on session totals (total_sales, etc.)
            session = get_active_session_locked(current_user)
            if not session:
                return error_response(
                    message=gettext("لا توجد جلسة كاشير مفتوحة. يرجى فتح جلسة أولاً."), status_code=403
                )

            # Validate session token for terminal-bound sessions
            token_error = _require_session_token(session, payload)
            if token_error:
                return token_error

            # Phase 4 — offline-first idempotency. The ledger row is created
            # inside THIS transaction: a rollback (any failure below) removes
            # it, so only a committed sale completes the key.
            idem_record = None
            if idempotency_key:
                idem_record, idem_stored, idem_error = _idempotent_begin("pos.checkout", payload, idempotency_key)
                if idem_error:
                    return idem_error
                if idem_stored is not None:
                    stored_body, stored_status = idem_stored
                    replay_data = {k: v for k, v in stored_body.items() if k != "success"}
                    return success_response(
                        data=replay_data,
                        meta={"idempotent_replay": True},
                        status_code=stored_status,
                    )

            response, kds_order = PosCheckoutService.checkout(
                payload=payload,
                user=current_user,
                session=session,
                shift=shift,
                tenant_id=int(tenant_id or 0),
                branch_id=branch_id,
                promotions_enabled=promotions_enabled,
                multi_tender_allowed=multi_tender_allowed,
            )
            if idem_record is not None:
                IdempotencyService.complete(idem_record, response, 200)
    except PosCheckoutError as exc:
        return error_response(message=exc.message, status_code=exc.status_code, meta=exc.payload)
    except PosOverrideError as exc:
        return error_response(message=str(exc), status_code=403)
    except TenantLimitError as exc:
        return error_response(message=str(exc), status_code=403, meta={"code": "PLAN_LIMIT"})
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)
    except IntegrityError:
        # Concurrent duplicate: the unique (tenant, endpoint, key) constraint
        # rejected our in-flight insert — the other request owns the key.
        if idempotency_key:
            return _idempotency_conflict_response()
        current_app.logger.error("POS checkout integrity error", exc_info=True)
        return error_response(message=gettext("فشل إنشاء الفاتورة. تحقق من البيانات وحاول مرة أخرى."), status_code=500)
    except Exception as exc:
        current_app.logger.error("POS checkout error: %s", exc, exc_info=True)
        return error_response(message=gettext("فشل إنشاء الفاتورة. تحقق من البيانات وحاول مرة أخرى."), status_code=500)

    if response.get("order_type") in ("dine_in", "takeaway", "delivery"):
        _notify_kds(
            {
                "type": "new_order",
                "order_id": kds_order.id,
                "order_number": kds_order.order_number,
                "tenant_id": response.get("tenant_id"),
            },
            tenant_id=response.get("tenant_id"),
        )

    _publish_cfd_refresh(response.get("tenant_id"), session.id)

    return success_response(data=response)


@pos_bp.route("/api/promotions/evaluate", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_promotions_evaluate():
    """Preview automatic promotions for a cart (no sale is created).

    Returns the tier-priced cart with promotional discounts applied, the
    rules that fired, and upsell prompt metadata for the register UI.
    """
    promotions_denied = _pos_feature_denied("pos_promotions")
    if promotions_denied:
        return promotions_denied
    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True)
    if payload is None:
        return error_response(message=gettext("بيانات غير صالحة."), status_code=400)

    lines = payload.get("lines") or []
    if not isinstance(lines, list) or not lines:
        return error_response(message=gettext("يرجى إضافة منتجات للسلة."), status_code=400)

    try:
        merged = merge_checkout_lines(lines)
    except ValueError:
        return error_response(message=gettext("بيانات السلة غير صالحة."), status_code=400)

    customer_type = "regular"
    customer_id = payload.get("customer_id")
    if customer_id:
        customer = tenant_get(Customer, int(customer_id or 0), or_404=False)
        if customer and customer.is_active:
            customer_type = customer.customer_type or "regular"

    tid = get_active_tenant_id(current_user)
    from services.pos_write_service import PosWriteService

    products = PosWriteService.products_by_ids([int(r["product_id"]) for r in merged], tid)

    cart = []
    for row in merged:
        product = products.get(int(row["product_id"]))
        if not product or not product.is_active:
            return error_response(message=gettext("يوجد منتج غير صالح داخل السلة."), status_code=400)
        if row["unit_price"] is not None:
            unit_price = Decimal(str(row["unit_price"])).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        else:
            unit_price = _pos_standard_price(product, customer_type, row["quantity"])
        cart.append(
            {
                "product_id": product.id,
                "quantity": row["quantity"],
                "unit_price": unit_price,
                "category_id": getattr(product, "category_id", None),
            }
        )

    try:
        evaluation = PromotionService.evaluate_cart(
            cart,
            tenant_id=tid,
            branch_id=get_active_branch_id(current_user),
        )
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)

    return success_response(data=_promotion_evaluation_json(evaluation))


@pos_bp.route("/api/carts")
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_carts_list():
    """Lightweight parked-cart list for the cashier's open session.

    Summaries only (id/label/totals/item-count) — no payload bloat.
    """
    session = get_active_session(current_user)
    limit = request.args.get("limit", 25, type=int)
    carts = PosCartService.list_carts(user=current_user, session=session, limit=limit)
    return success_response(data={"carts": [c.to_summary_dict() for c in carts]})


@pos_bp.route("/api/terminal/status")
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_terminal_status():
    """Report whether a push-to-terminal provider is configured."""
    from services import pos_terminal_service

    return success_response(data=pos_terminal_service.terminal_status())


@pos_bp.route("/api/terminal/connection_token", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_terminal_connection_token():
    """Mint a short-lived token for the register's browser→reader link."""
    from services import pos_terminal_service

    try:
        secret = pos_terminal_service.create_connection_token()
    except pos_terminal_service.PosTerminalError as exc:
        return error_response(message=str(exc), status_code=503)
    return success_response(data={"secret": secret})


@pos_bp.route("/api/terminal/payment_intent", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_terminal_payment_intent():
    """Create a card_present PaymentIntent for reader collection."""
    from services import pos_terminal_service
    from utils.currency_utils import resolve_tenant_base_currency

    payload = request.get_json(silent=True) or {}
    amount = payload.get("amount")
    currency = (
        payload.get("currency") or resolve_tenant_base_currency(tenant_id=get_active_tenant_id(current_user))
    ).strip() or "ILS"
    try:
        intent = pos_terminal_service.create_terminal_payment_intent(
            amount,
            currency=currency,
            tenant_id=get_active_tenant_id(current_user),
            sale_reference=payload.get("sale_reference"),
        )
    except pos_terminal_service.PosTerminalError as exc:
        return error_response(message=str(exc), status_code=503)
    return success_response(data=intent)


@pos_bp.route("/api/carts/park", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_carts_park():
    """Park (create) or re-park (update) a server-side cart tab."""
    payload, payload_error = _require_json_payload()
    if payload_error:
        return payload_error

    session, session_error = _require_active_session_guard()
    if session_error:
        return session_error
    # A terminal-bound session must present its token before a cart is
    # written (the resume/delete paths already enforce it); otherwise the
    # payload is trusted from an unauthenticated terminal.
    token_error = _require_session_token(session, payload)
    if token_error:
        return token_error

    try:
        with atomic_transaction("pos_cart_park"):
            cart = PosCartService.park_cart(
                user=current_user,
                session=session,
                payload=payload.get("payload"),
                label=payload.get("label"),
                cart_id=payload.get("cart_id"),
            )
    except LookupError as exc:
        return error_response(message=str(exc), status_code=404)
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)

    return success_response(data={"cart": cart.to_summary_dict()}, status_code=201)


@pos_bp.route("/api/carts/<int:cart_id>")
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_cart_retrieve(cart_id):
    """Resume a parked cart — atomic single-resume semantics (409 on double-resume).

    A tab belongs to the drawer that parked it: a cashier cannot resume
    another session's tab after switching registers.
    """
    session, session_error = _require_active_session_guard()
    if session_error:
        return session_error
    token_error = _require_session_token(session)
    if token_error:
        return token_error
    try:
        with atomic_transaction("pos_cart_resume"):
            cart = PosCartService.resume_cart(user=current_user, cart_id=cart_id)
            cart_session_id = getattr(cart, "session_id", None)
            if (
                isinstance(cart_session_id, int)
                and isinstance(getattr(session, "id", None), int)
                and cart_session_id != session.id
            ):
                raise LookupError(gettext("السلة لا تنتمي إلى الجلسة الحالية."))
    except LookupError as exc:
        return error_response(message=str(exc), status_code=404)
    except PosCartConflictError as exc:
        return error_response(message=str(exc), status_code=409)

    return success_response(data={"cart": cart.to_detail_dict()})


@pos_bp.route("/api/carts/<int:cart_id>", methods=["DELETE"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_cart_delete(cart_id):
    try:
        with atomic_transaction("pos_cart_delete"):
            PosCartService.delete_cart(user=current_user, cart_id=cart_id)
    except LookupError as exc:
        return error_response(message=str(exc), status_code=404)

    return success_response()


@pos_bp.route("/api/fast-cash")
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_fast_cash():
    """Dynamic fast-cash keys for a cart total + precomputed change per key."""
    total_raw = (request.args.get("total") or "").strip()
    if not total_raw:
        return error_response(message=gettext("الإجمالي مطلوب."), status_code=400)
    try:
        total = Decimal(str(total_raw))
    except InvalidOperation:
        return error_response(message=gettext("الإجمالي غير صالح."), status_code=400)
    if total < 0:
        return error_response(message=gettext("الإجمالي لا يمكن أن يكون سالباً."), status_code=400)

    currency = (request.args.get("currency") or "").strip().upper()
    if not currency:
        from utils.currency_utils import get_tenant_base_currency

        currency = get_tenant_base_currency(get_active_tenant_id(current_user))

    options = compute_fast_cash_options(total, currency=currency)
    return success_response(
        data={
            "total": float(total),
            "currency": currency,
            "options": [
                {
                    "amount": float(option["amount"]),
                    "change": float(option["change"]),
                    "is_exact": option["is_exact"],
                }
                for option in options
            ],
        }
    )


@pos_bp.route("/api/session/current")
@login_required
@permission_required("manage_sales")
def api_session_current():
    session = get_active_session(current_user)
    if not session:
        return success_response(data={"session": None})
    payload = {
        "id": session.id,
        "number": session.session_number,
        "opened_at": session.opened_at.isoformat(),
        "duration_minutes": session.duration_minutes,
        "opening_balance": float(session.opening_balance_cash or 0),
        "status": session.status,
        "terminal_id": session.terminal_id,
    }
    tid = get_active_tenant_id(current_user)
    payload["customer_display_url"] = url_for(
        "pos.customer_display",
        session_id=session.id,
        tenant_id=tid,
        token=issue_customer_display_token(session.id, cast(int, tid)),
    )
    if _can_view_expected():
        payload.update(
            {
                "total_sales": float(session.total_sales or 0),
                "total_cash_sales": float(session.total_cash_sales or 0),
                "total_card_sales": float(session.total_card_sales or 0),
            }
        )
    return success_response(data={"session": payload})


@pos_bp.route("/api/session/open", methods=["POST"])
@login_required
@permission_required("manage_sales")
def api_session_open():
    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True) or {}
    opening_balance = safe_decimal(payload.get("opening_balance"))
    notes = (payload.get("notes") or "").strip() or None
    terminal_id = (payload.get("terminal_id") or "").strip() or None

    branch_id = get_active_branch_id(current_user)
    if not branch_id:
        # Fallback: use tenant's main branch for global users or users without branch
        from models import Branch

        tenant_id = getattr(current_user, "tenant_id", None)
        if tenant_id:
            main_branch = Branch.query.filter_by(tenant_id=tenant_id, is_main=True, is_active=True).first()
            if main_branch:
                branch_id = main_branch.id
    if not branch_id:
        return error_response(message=gettext("لا يوجد فرع نشط. يرجى تحديد فرع."), status_code=400)

    idempotency_key = _extract_idempotency_key(payload)
    try:
        with atomic_transaction("pos_session_open"):
            # Phase 4 — offline retry safety: replay the original open instead
            # of erroring on a duplicate key, 409 on an in-flight duplicate.
            idem_record = None
            if idempotency_key:
                idem_record, idem_stored, idem_error = _idempotent_begin("pos.session_open", payload, idempotency_key)
                if idem_error:
                    return idem_error
                if idem_stored is not None:
                    stored_body, stored_status = idem_stored
                    replay_data = {k: v for k, v in stored_body.items() if k != "success"}
                    return success_response(
                        data=replay_data,
                        meta={"idempotent_replay": True},
                        status_code=stored_status,
                    )
            # Serialize drawer opening on (tenant, user, branch) and re-check
            # under the lock — an unlocked pre-check lets two requests both
            # pass and open two drawers. A paused drawer is live too.
            live = get_active_session_locked(current_user, branch_id)
            if not live:
                live = get_paused_session_locked(current_user, branch_id)
            if live:
                if idempotency_key:
                    return _idempotency_conflict_response()
                state = gettext("موقوفة") if live.status == "paused" else gettext("مفتوحة")
                return error_response(
                    message=gettext("توجد جلسة {state} بالفعل: {number}. يرجى التعامل معها أولاً.").format(
                        state=state, number=live.session_number
                    ),
                    status_code=409,
                )
            session = create_pos_session(
                current_user,
                branch_id,
                opening_balance,
                notes,
                terminal_id=terminal_id,
                refuse_existing=True,
            )

            session_token = None
            if session.terminal_id:
                session_token = issue_pos_session_token(session.id, session.user_id, session.terminal_id)
            response = {
                "success": True,
                "session": {
                    "id": session.id,
                    "number": session.session_number,
                    "opened_at": session.opened_at.isoformat(),
                    "opening_balance": float(session.opening_balance_cash or 0),
                    "status": session.status,
                    "terminal_id": session.terminal_id,
                },
                "session_token": session_token,
            }
            if idem_record is not None:
                IdempotencyService.complete(idem_record, response, 201)
    except ValueError as exc:
        # The locked duplicate guard rejects a second live drawer.
        return error_response(message=str(exc), status_code=409)
    except IntegrityError:
        if idempotency_key:
            return _idempotency_conflict_response()
        return error_response(message=gettext("تعذر فتح الجلسة. حاول مرة أخرى."), status_code=500)
    except Exception as exc:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("pos cart set item failed: %s", exc, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=400,
        )

    return success_response(data=response, status_code=201)


@pos_bp.route("/api/session/pause", methods=["POST"])
@login_required
@permission_required("manage_sales")
def api_session_pause():
    payload = request.get_json(silent=True) or {}
    session = get_active_session_locked(current_user)
    if not session:
        return error_response(message=gettext("لا توجد جلسة مفتوحة لإيقافها."), status_code=404)
    token_error = _require_session_token(session, payload)
    if token_error:
        return token_error
    try:
        with atomic_transaction("pos_session_pause"):
            session.pause()
            db.session.flush()
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)
    return success_response(data={"session": {"id": session.id, "status": session.status}})


@pos_bp.route("/api/session/resume", methods=["POST"])
@login_required
@permission_required("manage_sales")
def api_session_resume():
    payload = request.get_json(silent=True) or {}
    session = get_paused_session_locked(current_user)
    if not session:
        return error_response(message=gettext("لا توجد جلسة موقوفة لاستئنافها."), status_code=404)
    token_error = _require_session_token(session, payload)
    if token_error:
        return token_error
    try:
        with atomic_transaction("pos_session_resume"):
            session.resume()
            db.session.flush()
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)
    session_token = None
    if session.terminal_id:
        session_token = issue_pos_session_token(session.id, session.user_id, session.terminal_id)
    return success_response(
        data={
            "session": {"id": session.id, "status": session.status},
            "session_token": session_token,
        }
    )


@pos_bp.route("/api/session/close", methods=["POST"])
@login_required
@permission_required("manage_sales")
def api_session_close():
    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True) or {}
    # Blind close: the cashier's physical count is mandatory. The legacy
    # ``closing_balance`` key is still accepted as an alias.
    counted_raw = payload.get("counted_cash", payload.get("closing_balance"))
    if counted_raw is None:
        return error_response(
            message=gettext("المبلغ المعدود (counted_cash) مطلوب لإغلاق الجلسة."),
            status_code=400,
        )
    try:
        closing_cash = Decimal(str(counted_raw or "0"))
    except (InvalidOperation, TypeError, ValueError):
        return error_response(message=gettext("المبلغ المعدود غير صالح."), status_code=400)
    notes = (payload.get("notes") or "").strip() or None

    idempotency_key = _extract_idempotency_key(payload)
    if idempotency_key:
        # Replay check runs before the session guard: a replayed close whose
        # session is already closed must return the stored response, not 404.
        replay_response = _idempotent_replay_only("pos.session_close", payload, idempotency_key)
        if replay_response is not None:
            return replay_response

    session = _get_closable_session_locked(current_user)
    if not session:
        return error_response(message=gettext("لا توجد جلسة كاشير مفتوحة. يرجى فتح جلسة أولاً."), status_code=404)

    token_error = _require_session_token(session, payload)
    if token_error:
        return token_error

    try:
        with atomic_transaction("pos_session_close"):
            idem_record = None
            if idempotency_key:
                idem_record, idem_stored, idem_error = _idempotent_begin("pos.session_close", payload, idempotency_key)
                if idem_error:
                    return idem_error
                if idem_stored is not None:
                    stored_body, stored_status = idem_stored
                    replay_data = {k: v for k, v in stored_body.items() if k != "success"}
                    return success_response(
                        data=replay_data,
                        meta={"idempotent_replay": True},
                        status_code=stored_status,
                    )
            close_pos_session(session, closing_cash, notes)
            response = {"success": True, "session": _session_report_payload(session, _can_view_expected())}
            if idem_record is not None:
                IdempotencyService.complete(idem_record, response, 200)
    except IntegrityError:
        if idempotency_key:
            return _idempotency_conflict_response()
        return error_response(message=gettext("تعذر إغلاق الجلسة. حاول مرة أخرى."), status_code=500)
    except Exception as exc:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("pos cart update item failed: %s", exc, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=400,
        )

    return success_response(data=response)


@pos_bp.route("/api/session/report")
@login_required
@permission_required("manage_sales")
def api_session_report():
    session_id = request.args.get("session_id", type=int)
    if session_id:
        session = tenant_get(PosSession, session_id)
        if not session:
            return error_response(message=gettext("الجلسة غير موجودة."), status_code=404)
        # A cashier may only read their own drawer; managers with expected-
        # balance visibility may read any session in their branch scope.
        if not _can_view_expected() and session.user_id != current_user.id:
            return error_response(message=gettext("لا صلاحية لعرض هذه الجلسة."), status_code=403)
        scoped_branch = branch_scope_id()
        if scoped_branch is not None and session.branch_id != scoped_branch:
            return error_response(message=gettext("لا صلاحية لعرض هذه الجلسة."), status_code=403)
    else:
        session = get_active_session(current_user) or get_paused_session(current_user)
        if not session:
            return success_response(
                data={"session": None},
                message=gettext("لا توجد جلسة مفتوحة."),
            )

    return success_response(data={"session": _session_report_payload(session, _can_view_expected())})


def _get_active_shift(user=None) -> PosShift | None:
    from utils.tenanting import get_active_tenant_id

    tid = get_active_tenant_id(current_user)
    if not tid:
        return None
    session = get_active_session(current_user)
    if not session:
        return None
    return (
        tenant_query(PosShift)
        .filter(
            PosShift.session_id == session.id,
            PosShift.user_id == current_user.id,
            PosShift.status == PosShift.SHIFT_OPEN,
        )
        .order_by(PosShift.id.desc())
        .first()
    )


@pos_bp.route("/api/shift/current")
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_shift_current():
    shifts_denied = _pos_feature_denied("pos_shifts")
    if shifts_denied:
        return shifts_denied
    shift = _get_active_shift(current_user)
    if not shift:
        return success_response(data={"shift": None})
    return success_response(data={"shift": shift.to_dict(include_sensitive=_can_view_expected())})


@pos_bp.route("/api/shift/open", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_shift_open():
    shifts_denied = _pos_feature_denied("pos_shifts")
    if shifts_denied:
        return shifts_denied
    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True) or {}
    starting_cash = payload.get("starting_cash", 0) or 0

    session = get_active_session(current_user)
    if not session:
        return error_response(message=gettext("لا توجد جلسة كاشير مفتوحة. يرجى فتح جلسة أولاً."), status_code=403)

    existing = _get_active_shift(current_user)
    if existing:
        return error_response(message=gettext(f"يوجد وردية مفتوحة: {existing.shift_number}."), status_code=409)

    try:
        with atomic_transaction("pos_shift_open"):
            shift = create_pos_shift(
                session=session,
                user=current_user,
                starting_cash=Decimal(str(starting_cash)),
            )
    except Exception as exc:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("pos cart remove item failed: %s", exc, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=400,
        )

    return success_response(
        data={"shift": shift.to_dict(include_sensitive=_can_view_expected())},
        status_code=201,
    )


@pos_bp.route("/api/shift/reconcile", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_shift_reconcile():
    shifts_denied = _pos_feature_denied("pos_shifts")
    if shifts_denied:
        return shifts_denied
    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True) or {}
    # Blind close: the cashier's physical count is mandatory — no silent zero.
    if payload.get("actual_cash") is None:
        return error_response(
            message=gettext("المبلغ المعدود (actual_cash) مطلوب لتسوية الوردية."),
            status_code=400,
        )
    try:
        actual_cash = Decimal(str(payload.get("actual_cash") or "0"))
    except (InvalidOperation, TypeError, ValueError):
        return error_response(message=gettext("المبلغ المعدود غير صالح."), status_code=400)
    notes = (payload.get("notes") or "").strip() or None

    shift = _get_active_shift(current_user)
    if not shift:
        return error_response(message=gettext("لا توجد وردية مفتوحة."), status_code=404)

    try:
        with atomic_transaction("pos_shift_reconcile"):
            _accumulate_shift_totals(shift)
            shift.reconcile(actual_cash, notes)
            db.session.flush()
    except Exception as exc:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("pos cart discount failed: %s", exc, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=400,
        )

    return success_response(data={"shift": shift.to_dict(include_sensitive=_can_view_expected())})


@pos_bp.route("/api/shift/close", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_shift_close():
    shifts_denied = _pos_feature_denied("pos_shifts")
    if shifts_denied:
        return shifts_denied
    # _get_active_shift() means "the shift a checkout may post to", i.e. open.
    # A reconciled shift is exactly the one this endpoint exists to close, so
    # looking it up through the open-only helper made close unreachable: the
    # reconcile always turned the row to "reconciled" and close then 404'd.
    session = get_active_session(current_user)
    shift = None
    if session:
        shift = (
            tenant_query(PosShift)
            .filter(
                PosShift.session_id == session.id,
                PosShift.user_id == current_user.id,
                PosShift.status.in_([PosShift.SHIFT_OPEN, PosShift.SHIFT_RECONCILED]),
            )
            .order_by(PosShift.id.desc())
            .first()
        )
    if not shift:
        return error_response(message=gettext("لا توجد وردية مفتوحة."), status_code=404)

    if shift.status == PosShift.SHIFT_OPEN:
        return error_response(message=gettext("يرجى تسوية الوردية قبل إغلاقها."), status_code=400)

    try:
        with atomic_transaction("pos_shift_close"):
            shift.close()
            db.session.flush()
    except Exception as exc:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("pos cart hold failed: %s", exc, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=400,
        )

    return success_response(data={"shift": shift.to_dict(include_sensitive=_can_view_expected())})


def _accumulate_shift_totals(shift: PosShift):
    """Recompute shift totals with per-payment base-currency conversion.

    Payment rows are capped at invoice totals (overpayment is an unlinked
    prepayment), so the cash figure is NET. It is grossed up by the shift's
    tracked ``total_change_given`` so ``reconcile()`` derives:
    expected = starting + gross tender − change + pay-ins − pay-outs.
    Pay-in/out totals are recomputed from PosCashMovement rows.

    NOTE: shift close posts NO GL — Cash Over/Short journals are posted at
    session close only (single posting level, no double-posting).
    """
    from models.pos_cash_movement import PosCashMovement
    from services.pos_write_service import PosWriteService

    sales = PosWriteService.session_sales(shift.tenant_id, shift.session_id)
    total = Decimal("0")
    cash = Decimal("0")
    card = Decimal("0")
    for sale in sales:
        total += Decimal(str(sale.total_amount or 0))
        for payment in sale.payments:
            method = getattr(payment, "payment_method", "")
            amt = payment_amount_base(payment, tenant_id=shift.tenant_id)
            if method == "cash":
                cash += amt
            elif method in ("card", "bank_transfer", "e_wallet"):
                card += amt

    change_given = Decimal(str(shift.total_change_given or 0))
    pay_ins = Decimal("0")
    pay_outs = Decimal("0")
    movements = PosWriteService.shift_cash_movements(shift.tenant_id, shift.id)
    for movement in movements:
        amount = Decimal(str(movement.amount or 0))
        if movement.movement_type == PosCashMovement.TYPE_PAY_IN:
            pay_ins += amount
        elif movement.movement_type == PosCashMovement.TYPE_PAY_OUT:
            pay_outs += amount

    shift.total_sales = total
    shift.total_cash_sales = cash + change_given
    shift.total_card_sales = card
    shift.total_pay_ins = pay_ins
    shift.total_pay_outs = pay_outs


# ─── Phase 3 — manager overrides, drawer, cash movements ───


@pos_bp.route("/api/authorize-override", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_authorize_override():
    """Exchange a supervisor PIN for a short-lived, single-use override token."""
    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True)
    if payload is None:
        return error_response(message=gettext("بيانات غير صالحة."), status_code=400)
    pin = str(payload.get("pin") or "")
    action = (payload.get("action") or "").strip()

    session = get_active_session(current_user)
    try:
        with atomic_transaction("pos_authorize_override"):
            token_row = PosOverrideService.authorize_with_pin(
                pin=pin,
                action=action,
                cashier=current_user,
                session=session,
            )
            override_token = sign_override_token(token_row)
    except PosOverrideError as exc:
        return error_response(message=str(exc), status_code=403)
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)

    return success_response(
        data={
            "override_token": override_token,
            "action": token_row.action,
            "expires_in": OVERRIDE_TOKEN_TTL_SECONDS,
        }
    )


@pos_bp.route("/api/supervisor-pin", methods=["POST"])
@login_required
@permission_required(PermissionEnum.POS_AUTHORIZE_OVERRIDE)
def api_supervisor_pin_set():
    """Set/rotate the current supervisor's own override PIN."""
    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True)
    if payload is None:
        return error_response(message=gettext("بيانات غير صالحة."), status_code=400)
    pin = str(payload.get("pin") or "").strip()
    if not pin.isdigit() or not (4 <= len(pin) <= 8):
        return error_response(message=gettext("الرمز السري يجب أن يكون 4-8 أرقام."), status_code=400)
    with atomic_transaction("pos_supervisor_pin_set"):
        current_user.set_supervisor_pin(pin)
        db.session.flush()
        LoggingCore.log_audit(
            "pos_supervisor_pin_set",
            "users",
            current_user.id,
            {"user_id": current_user.id},
            severity="medium",
        )
    return success_response()


@pos_bp.route("/api/drawer/open", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_drawer_open():
    """No-sale cash drawer open — always requires pos_no_sale_drawer or a
    supervisor override token, and is audit-logged with both actors."""
    payload, payload_error = _require_json_payload()
    if payload_error:
        return payload_error

    session, session_error = _require_active_session_guard()
    if session_error:
        return session_error

    token_error = _require_session_token(session, payload)
    if token_error:
        return token_error

    reason = (payload.get("reason") or "").strip()
    try:
        with atomic_transaction("pos_drawer_open"):
            supervisor_id = PosOverrideService.require_permission_or_override(
                user=current_user,
                action="no_sale_drawer",
                override_token=payload.get("override_token"),
            )
            LoggingCore.log_audit(
                "pos_no_sale_drawer",
                "pos",
                session.id,
                {
                    "session_id": session.id,
                    "reason": reason,
                    "cashier_user_id": current_user.id,
                    "supervisor_user_id": supervisor_id,
                },
                severity="high",
            )
            log_pos_fraud_signal(
                "drawer_open",
                user_id=current_user.id,
                session_id=session.id,
                branch_id=session.branch_id,
                details={"reason": reason, "supervisor_user_id": supervisor_id},
            )
    except PosOverrideError as exc:
        log_security(
            f"Drawer open denied: {exc}",
            tenant_id=session.tenant_id,
            event="drawer_open_denied",
            session_id=session.id,
            cashier_user_id=current_user.id,
            channel="json",
        )
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("pos shift close failed: %s", exc, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=403,
        )

    # Best-effort hardware kick — a drawer hardware failure must not undo the
    # audit record, and must not leak internals to the client.
    drawer_kicked = False
    try:
        response = requests.post(f"{_HARDWARE_AGENT_URL}/drawer/open", json={"session_id": session.id}, timeout=2)
        drawer_kicked = response.status_code < 400
    except Exception:
        log_hardware(
            "POS drawer hardware agent unreachable on drawer kick",
            tenant_id=session.tenant_id,
            event="hardware_agent_unreachable",
            agent_operation="drawer/open",
            session_id=session.id,
        )
        current_app.logger.warning("POS drawer hardware agent unreachable", exc_info=True)

    return success_response(data={"drawer_kicked": drawer_kicked})


@pos_bp.route("/api/cash-movements", methods=["GET"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_cash_movements_list():
    """Pay-in/out movements for the cashier's active session.

    A specific ``session_id`` may be listed only with expected-balance
    visibility (managers/owners) — it exposes drawer composition.
    """
    shifts_denied = _pos_feature_denied("pos_shifts")
    if shifts_denied:
        return shifts_denied
    session_id = request.args.get("session_id", type=int)
    if session_id:
        if not _can_view_expected():
            return error_response(message=gettext("ليس لديك صلاحية عرض حركات هذه الجلسة."), status_code=403)
        session = tenant_get(PosSession, session_id)
        if not session:
            return error_response(message=gettext("الجلسة غير موجودة."), status_code=404)
    else:
        session = get_active_session(current_user)
        if not session:
            return success_response(data={"movements": []})

    limit = request.args.get("limit", 100, type=int)
    movements = PosCashMovementService.list_movements(user=current_user, session=session, limit=limit)
    return success_response(data={"movements": [m.to_dict() for m in movements]})


@pos_bp.route("/api/cash-movements", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_cash_movement_create():
    """Create a pay-in / pay-out with immediate balanced GL posting.

    Pay-outs always require ``pos_pay_in_out`` or a supervisor override;
    pay-ins follow the same gate for drawer integrity.
    """
    shifts_denied = _pos_feature_denied("pos_shifts")
    if shifts_denied:
        return shifts_denied
    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True)
    if payload is None:
        return error_response(message=gettext("بيانات غير صالحة."), status_code=400)

    movement_type = (payload.get("type") or payload.get("movement_type") or "").strip()
    if movement_type not in ("pay_in", "pay_out"):
        return error_response(message=gettext("نوع الحركة يجب أن يكون pay_in أو pay_out."), status_code=400)
    try:
        amount = Decimal(str(payload.get("amount") or "0"))
    except (InvalidOperation, TypeError, ValueError):
        return error_response(message=gettext("مبلغ الحركة غير صالح."), status_code=400)
    reason = (payload.get("reason") or "").strip()

    session = get_active_session_locked(current_user)
    if not session:
        if get_paused_session(current_user):
            return _paused_session_error_response()
        return error_response(message=gettext("لا توجد جلسة كاشير مفتوحة. يرجى فتح جلسة أولاً."), status_code=403)
    token_error = _require_session_token(session, payload)
    if token_error:
        return token_error

    shift = _get_active_shift(current_user)
    idempotency_key = _extract_idempotency_key(payload)
    try:
        with atomic_transaction("pos_cash_movement"):
            idem_record = None
            if idempotency_key:
                idem_record, idem_stored, idem_error = _idempotent_begin("pos.cash_movement", payload, idempotency_key)
                if idem_error:
                    return idem_error
                if idem_stored is not None:
                    stored_body, stored_status = idem_stored
                    replay_data = {k: v for k, v in stored_body.items() if k != "success"}
                    return success_response(
                        data=replay_data,
                        meta={"idempotent_replay": True},
                        status_code=stored_status,
                    )
            supervisor_id = PosOverrideService.require_permission_or_override(
                user=current_user,
                action=movement_type,
                override_token=payload.get("override_token"),
            )
            movement = PosCashMovementService.create_movement(
                user=current_user,
                session=session,
                shift=shift,
                movement_type=movement_type,
                amount=amount,
                reason=reason,
                authorized_by_user_id=supervisor_id,
            )
            response = {"movement": movement.to_dict()}
            if idem_record is not None:
                IdempotencyService.complete(idem_record, response, 201)
    except PosOverrideError as exc:
        return error_response(message=str(exc), status_code=403)
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)
    except IntegrityError:
        if idempotency_key:
            return _idempotency_conflict_response()
        current_app.logger.error("POS cash movement integrity error", exc_info=True)
        raise

    return success_response(data=response, status_code=201)


@pos_bp.route("/api/carts/<int:cart_id>/void-line", methods=["POST"])
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_cart_void_line(cart_id):
    """Void a single line from a parked cart — requires pos_void_line or a
    supervisor override token; both actors are audit-logged."""
    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True)
    if payload is None:
        return error_response(message=gettext("بيانات غير صالحة."), status_code=400)

    session = get_active_session(current_user)
    if not session:
        if get_paused_session(current_user):
            return _paused_session_error_response()
        return error_response(message=gettext("لا توجد جلسة كاشير مفتوحة."), status_code=403)
    token_error = _require_session_token(session, payload)
    if token_error:
        return token_error

    try:
        product_id = int(payload.get("product_id") or 0)
    except (TypeError, ValueError):
        return error_response(message=gettext("معرف المنتج غير صالح."), status_code=400)
    if not product_id:
        return error_response(message=gettext("معرف المنتج مطلوب."), status_code=400)

    try:
        with atomic_transaction("pos_void_line"):
            supervisor_id = PosOverrideService.require_permission_or_override(
                user=current_user,
                action="void_line",
                override_token=payload.get("override_token"),
            )
            cart = PosCartService.void_line(user=current_user, cart_id=cart_id, product_id=product_id)
            LoggingCore.log_audit(
                "pos_void_line",
                "pos_carts",
                cart.id,
                {
                    "cart_id": cart.id,
                    "product_id": product_id,
                    "session_id": session.id,
                    "cashier_user_id": current_user.id,
                    "supervisor_user_id": supervisor_id,
                },
                severity="high",
            )
            log_pos_fraud_signal(
                "void_line",
                user_id=current_user.id,
                session_id=session.id,
                branch_id=session.branch_id,
                details={
                    "cart_id": cart.id,
                    "product_id": product_id,
                    "supervisor_user_id": supervisor_id,
                },
            )
    except PosOverrideError as exc:
        return error_response(message=str(exc), status_code=403)
    except LookupError as exc:
        return error_response(message=str(exc), status_code=404)
    except PosCartConflictError as exc:
        return error_response(message=str(exc), status_code=409)
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)

    return success_response(data={"cart": cart.to_summary_dict()})


# ─── Phase 4 — omnichannel: receipt lookup, smart returns, cross-branch stock ───


@pos_bp.route("/api/receipts/lookup")
@login_required
@permission_required(PermissionEnum.POS_RETURN)
def api_receipt_lookup():
    """Exact receipt lookup for the POS returns screen.

    Tenant isolation is absolute and branch scope is enforced; a miss is a
    uniform 404 so cross-tenant probing is indistinguishable from a wrong
    number. The ``pos_return`` permission (not the HTML returns flow's
    own-sales rule) gates this endpoint.
    """
    returns_denied = _pos_feature_denied("pos_returns")
    if returns_denied:
        return returns_denied

    number = (request.args.get("number") or request.args.get("barcode") or "").strip()
    try:
        receipt = PosRmaService.lookup_receipt(current_user, number)
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)
    if receipt is None:
        return error_response(message=gettext("الإيصال غير موجود."), status_code=404)
    return success_response(data={"receipt": receipt})


@pos_bp.route("/api/returns", methods=["POST"])
@login_required
@permission_required(PermissionEnum.POS_RETURN)
def api_pos_return_create():
    """Smart RMA at the register — wraps ReturnService.create_return.

    The reversal always uses the ORIGINAL sale's exchange rate and reverses
    promotional discounts proportionally (exact GL parity). ``refund_method``
    defaults to 'credit' (AR credit); 'cash' settles from the session drawer
    and decrements the expected drawer via ``total_cash_refunds``.
    """
    returns_denied = _pos_feature_denied("pos_returns")
    if returns_denied:
        return returns_denied

    if not request.is_json:
        return error_response(message=gettext("Content-Type يجب أن يكون application/json."), status_code=415)
    payload = request.get_json(silent=True)
    if payload is None:
        return error_response(message=gettext("بيانات غير صالحة."), status_code=400)

    session = get_active_session(current_user)
    if not session:
        if get_paused_session(current_user):
            return _paused_session_error_response()
        return error_response(message=gettext("لا توجد جلسة كاشير مفتوحة. يرجى فتح جلسة أولاً."), status_code=403)
    token_error = _require_session_token(session, payload)
    if token_error:
        return token_error

    refund_method = (payload.get("refund_method") or "credit").strip().lower()
    return_lines = payload.get("lines") or []
    if not isinstance(return_lines, list) or not return_lines:
        return error_response(message=gettext("يرجى تحديد أصناف المرتجع."), status_code=400)
    notes = (payload.get("notes") or "").strip() or None

    # Resolve OUTSIDE the transaction: a 404 here must not commit an
    # in-flight idempotency row that would poison the key for retries.
    sale_id = PosRmaService.resolve_sale_id(
        current_user,
        sale_id=payload.get("sale_id"),
        sale_number=payload.get("sale_number") or payload.get("receipt_number"),
    )
    if sale_id is None:
        return error_response(message=gettext("الإيصال غير موجود."), status_code=404)

    idempotency_key = _extract_idempotency_key(payload)
    try:
        with atomic_transaction("pos_return_create"):
            idem_record = None
            if idempotency_key:
                idem_record, idem_stored, idem_error = _idempotent_begin("pos.return", payload, idempotency_key)
                if idem_error:
                    return idem_error
                if idem_stored is not None:
                    stored_body, stored_status = idem_stored
                    replay_data = {k: v for k, v in stored_body.items() if k != "success"}
                    return success_response(
                        data=replay_data,
                        meta={"idempotent_replay": True},
                        status_code=stored_status,
                    )

            product_return, refund_payment = PosRmaService.create_pos_return(
                user=current_user,
                session=session,
                shift=_get_active_shift(current_user),
                sale_id=sale_id,
                return_lines=return_lines,
                refund_method=refund_method,
                notes=notes,
            )
            log_mutation(
                "create",
                "ProductReturn",
                product_return.id,
                {
                    "return_number": product_return.return_number,
                    "sale_id": sale_id,
                    "source": "pos",
                    "refund_method": refund_method,
                    "amount": float(product_return.refund_amount or 0),
                },
            )
            response = {
                "success": True,
                "return_id": product_return.id,
                "return_number": product_return.return_number,
                "sale_id": sale_id,
                "refund_method": refund_method,
                "refund_amount": float(product_return.refund_amount or 0),
                "currency": product_return.currency,
                "exchange_rate": float(product_return.exchange_rate or 1),
                "amount_base": float(product_return.amount_aed or 0),
                "refund_payment_number": (refund_payment.payment_number if refund_payment is not None else None),
            }
            if idem_record is not None:
                IdempotencyService.complete(idem_record, response, 201)
    except IntegrityError:
        if idempotency_key:
            return _idempotency_conflict_response()
        current_app.logger.error("POS return integrity error", exc_info=True)
        return error_response(message=gettext("فشل إنشاء المرتجع. حاول مرة أخرى."), status_code=500)
    except ValueError as exc:
        return error_response(message=str(exc), status_code=400)
    except Exception as exc:
        current_app.logger.error("POS return error: %s", exc, exc_info=True)
        return error_response(message=gettext("فشل إنشاء المرتجع. تحقق من البيانات وحاول مرة أخرى."), status_code=500)

    return success_response(data=response, status_code=201)


@pos_bp.route("/api/stock/lookup")
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_stock_lookup():
    """Cross-branch stock visibility — per-warehouse on-hand breakdown across
    the tenant's accessible branches (single grouped aggregate, no N+1)."""
    product_id = request.args.get("product_id", type=int)
    barcode = (request.args.get("barcode") or request.args.get("sku") or "").strip() or None
    if not product_id and not barcode:
        return error_response(message=gettext("معرف المنتج أو الباركود مطلوب."), status_code=400)
    try:
        result = PosRmaService.stock_breakdown(current_user, product_id=product_id, barcode=barcode)
    except (TypeError, ValueError):
        return error_response(message=gettext("معرف المنتج غير صالح."), status_code=400)
    if result is None:
        return error_response(message=gettext("المنتج غير موجود."), status_code=404)
    return success_response(data=result)


_HARDWARE_AGENT_URL = _os.environ.get("POS_HARDWARE_AGENT_URL", "http://127.0.0.1:8567")
# SSE subscriber registries are shared by request threads and by the backplane
# reader threads. Every mutation/iteration goes through this lock so a register
# cannot race a broadcast or a teardown.
_SSE_SUBSCRIBERS_LOCK = threading.Lock()
_SSE_HEARTBEAT_SECONDS = 15.0
_KDS_SUBSCRIBERS: list[tuple[int | None, _queue.Queue]] = []
_CFD_SUBSCRIBERS: list[tuple[int, int, _queue.Queue]] = []


def _notify_kds(data, tenant_id: int | None = None):
    msg = f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
    target_tid = tenant_id if tenant_id is not None else data.get("tenant_id")
    stale: list[tuple[int | None, _queue.Queue]] = []
    with _SSE_SUBSCRIBERS_LOCK:
        subscribers = list(_KDS_SUBSCRIBERS)
    for sub_tid, q in subscribers:
        if target_tid is not None and sub_tid is not None and sub_tid != target_tid:
            continue
        try:
            q.put_nowait(msg)
        except Exception:
            stale.append((sub_tid, q))
    if stale:
        with _SSE_SUBSCRIBERS_LOCK:
            for entry in stale:
                if entry in _KDS_SUBSCRIBERS:
                    _KDS_SUBSCRIBERS.remove(entry)
    if target_tid is not None:
        sse_backplane.publish(f"pos:kds:{target_tid}", {"type": "refresh", "tenant_id": target_tid, "ts": time.time()})


def _publish_cfd_refresh(tenant_id: int, session_id: int) -> None:
    """Nudge customer-display streams (this worker + peers via Redis) to
    rebuild the authoritative payload from the DB."""
    if not tenant_id or not session_id:
        return
    payload = {"type": "refresh", "tenant_id": tenant_id, "session_id": session_id, "ts": time.time()}
    stale: list[tuple[int, int, _queue.Queue]] = []
    with _SSE_SUBSCRIBERS_LOCK:
        subscribers = list(_CFD_SUBSCRIBERS)
    for sub_tid, sub_sid, q in subscribers:
        if sub_tid != tenant_id or sub_sid != session_id:
            continue
        try:
            q.put_nowait(payload)
        except Exception:
            stale.append((sub_tid, sub_sid, q))
    if stale:
        with _SSE_SUBSCRIBERS_LOCK:
            for entry in stale:
                if entry in _CFD_SUBSCRIBERS:
                    _CFD_SUBSCRIBERS.remove(entry)
    sse_backplane.publish(f"pos:cfd:{tenant_id}:{session_id}", payload)


def _sse_message(message):
    """Render a queue item as an SSE data frame.

    In-process notifications arrive pre-rendered as strings; messages fed in by
    the Redis backplane arrive as dicts and are serialised here.
    """
    if isinstance(message, str):
        return message
    return f"data: {json.dumps(message, ensure_ascii=False, default=str)}\n\n"


@pos_bp.route("/api/kds/stream")
@login_required
@permission_required("view_kds")
def kds_stream():
    subscriber_tid = get_active_tenant_id(current_user)

    def stream():
        q: _queue.Queue = _queue.Queue()
        subscriber = (subscriber_tid, q)
        channel = f"pos:kds:{subscriber_tid}" if subscriber_tid is not None else None
        with _SSE_SUBSCRIBERS_LOCK:
            _KDS_SUBSCRIBERS.append(subscriber)
        # Cross-worker updates are published to this channel by _notify_kds.
        # Without the subscription a KDS client pinned to another worker never
        # sees orders raised on this one.
        unsubscribe = sse_backplane.subscribe(channel, q) if channel else None
        try:
            while True:
                try:
                    msg = q.get(timeout=_SSE_HEARTBEAT_SECONDS)
                except _queue.Empty:
                    # A keep-alive frame forces a write to the socket: a
                    # half-open client raises here, unwinding into finally.
                    yield ": keep-alive\n\n"
                    continue
                yield _sse_message(msg)
        finally:
            if unsubscribe:
                unsubscribe()
            with _SSE_SUBSCRIBERS_LOCK:
                if subscriber in _KDS_SUBSCRIBERS:
                    _KDS_SUBSCRIBERS.remove(subscriber)

    return stream(), {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
    }


@pos_bp.route("/api/kds/orders")
@login_required
@permission_required("view_kds")
def kds_orders():
    from models import PosKdsOrder

    orders = tenant_query(PosKdsOrder).order_by(PosKdsOrder.created_at.desc()).limit(50).all()
    return success_response(
        data=[
            {
                "id": o.id,
                "order_number": o.order_number,
                "status": o.status,
                "created_at": o.created_at.isoformat(),
                "items": json.loads(o.items_json),
            }
            for o in orders
        ]
    )


@pos_bp.route("/api/kds/orders/<int:order_id>/status", methods=["POST"])
@login_required
@permission_required("view_kds")
def kds_update_status(order_id):
    from datetime import datetime

    from models import PosKdsOrder

    tid = get_active_tenant_id(current_user)
    order = tenant_query(PosKdsOrder).filter_by(id=order_id).first()
    if not order:
        return error_response(message=gettext("الطلب غير موجود"), status_code=404)
    payload = request.get_json(silent=True) or {}
    new_status = payload.get("status", "")
    if new_status not in ("pending", "preparing", "ready", "served", "cancelled"):
        return error_response(message=gettext("حالة غير صالحة"), status_code=400)
    with atomic_transaction("pos_kds_status"):
        order.status = new_status
        if new_status in ("served", "cancelled"):
            order.completed_at = datetime.now(UTC)
        order.updated_at = datetime.now(UTC)
    _notify_kds(
        {
            "type": "status_update",
            "order_id": order.id,
            "status": new_status,
            "tenant_id": tid,
        },
        tenant_id=tid,
    )
    if order.sale is not None and order.sale.pos_session_id:
        _publish_cfd_refresh(cast(int, tid), order.sale.pos_session_id)
    return success_response()


@pos_bp.route("/kds")
@login_required
@permission_required("view_kds")
def kds_dashboard():
    return render_template("pos/kds.html")


@pos_bp.route("/api/customer-display/<int:session_id>/stream")
def customer_display_stream(session_id):
    display_tenant_id = request.args.get("tenant_id", type=int)
    display_token = request.args.get("token", "")
    if not display_tenant_id or not verify_customer_display_token(session_id, display_tenant_id, display_token):
        return error_response(message=gettext("رابط شاشة العرض غير صالح."), status_code=403)

    def _current_payload():
        session = db.session.get(PosSession, session_id)
        if not session or session.tenant_id != display_tenant_id:
            return {"type": "closed"}
        from services.pos_write_service import PosWriteService

        sales = PosWriteService.recent_session_sales(session.tenant_id, session_id)
        if not sales:
            return {"type": "waiting"}
        latest = sales[0]
        kds_order = PosWriteService.kds_order_for_sale(latest.id, session.tenant_id)
        return build_cfd_order_payload(latest, kds_order.status if kds_order else "confirmed")

    # A streaming response body is consumed after Flask has popped the request
    # context. Hold the app object here and open a fresh context per poll —
    # Flask-SQLAlchemy also removes the scoped session on that teardown, so the
    # display never reuses a stale ORM identity map.
    app = current_app._get_current_object()

    def stream():
        q: _queue.Queue = _queue.Queue()
        subscriber = (display_tenant_id, session_id, q)
        with _SSE_SUBSCRIBERS_LOCK:
            _CFD_SUBSCRIBERS.append(subscriber)
        channel = f"pos:cfd:{display_tenant_id}:{session_id}"
        unsubscribe = sse_backplane.subscribe(channel, q)
        last_sent = None
        last_emit = time.monotonic()
        try:
            while True:
                with app.app_context():
                    payload = _current_payload()
                if payload.get("type") == "closed":
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    break
                encoded = json.dumps(payload, ensure_ascii=False)
                if encoded != last_sent:
                    last_sent = encoded
                    last_emit = time.monotonic()
                    yield f"data: {encoded}\n\n"
                # Push-responsive wait: drain refresh messages (in-process or
                # Redis backplane) every 0.1s, full DB re-poll every ~3s.
                for _ in range(30):
                    with contextlib.suppress(_queue.Empty):
                        while True:
                            q.get_nowait()
                    time.sleep(0.1)
                # Force a periodic write so a half-open client fails here and
                # unwinds into finally instead of leaking its subscriber slot.
                if time.monotonic() - last_emit >= _SSE_HEARTBEAT_SECONDS:
                    yield ": keep-alive\n\n"
                    last_emit = time.monotonic()
        finally:
            if unsubscribe:
                unsubscribe()
            with _SSE_SUBSCRIBERS_LOCK:
                if subscriber in _CFD_SUBSCRIBERS:
                    _CFD_SUBSCRIBERS.remove(subscriber)

    return stream(), {"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}


@pos_bp.route("/customer-display")
def customer_display():
    session_id = request.args.get("session_id", type=int)
    tenant_id = request.args.get("tenant_id", type=int)
    token = request.args.get("token", "")
    if not session_id or not tenant_id or not verify_customer_display_token(session_id, tenant_id, token):
        abort(403)
    return render_template("pos/customer_display.html")


@pos_bp.route("/receipt/<int:sale_id>")
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def thermal_receipt(sale_id):
    from models import Sale
    from models.pos_floor import PosTable
    from models.pos_order_type import PosOrderType

    sale = tenant_get(Sale, sale_id)
    if not sale:
        abort(404)
    customer = sale.customer
    order_type_label = None
    if sale.order_type:
        ot = PosOrderType.get_by_code(sale.tenant_id, sale.order_type)
        order_type_label = ot.display_name if ot else sale.order_type
    table_label = None
    if getattr(sale, "table_id", None):
        tbl = tenant_get(PosTable, sale.table_id)
        table_label = tbl.label if tbl else None
    return render_template(
        "pos/receipt.html",
        sale=sale,
        customer=customer,
        order_type_label=order_type_label,
        table_label=table_label,
    )


@pos_bp.route("/api/sale/<int:sale_id>/print-tickets")
@login_required
@permission_required(PermissionEnum.MANAGE_SALES)
def api_sale_print_tickets(sale_id):
    """Per-printer ESC/POS ticket payloads for split printing.

    The register posts each ticket to its target: agent_* printers go to
    the localhost hardware agent, webusb/webserial are printed directly
    from the browser via static/js/pos/escpos-printer.js.
    """
    from models import PosPrinter, Sale

    sale = tenant_get(Sale, sale_id)
    if not sale:
        return error_response(message=gettext("الفاتورة غير موجودة."), status_code=404)
    printers = PosPrinter.for_tenant(sale.tenant_id)
    if not printers:
        return success_response(data={"tickets": []})
    tickets = build_print_tickets(sale, printers)
    return success_response(data={"tickets": tickets})


@pos_bp.route("/api/hardware/print-receipt", methods=["POST"])
@login_required
@permission_required("manage_sales")
def hardware_print_receipt():
    """توجيه طباعة الفاتورة إلى وكيل الأجهزة المحلي"""
    try:
        body = request.get_data()
        resp = requests.post(
            f"{_HARDWARE_AGENT_URL}/print-receipt",
            data=body,
            headers={"Content-Type": "application/json"},
            timeout=10,
            verify=True,
        )
        result = resp.json()
        return success_response(data=result, status_code=resp.status_code)
    except requests.RequestException:
        log_hardware(
            "POS hardware agent unreachable on print-receipt",
            tenant_id=getattr(g, "active_tenant_id", None),
            event="hardware_agent_unreachable",
            agent_operation="print-receipt",
        )
        return error_response(
            # Name the feature, not a file that may be removed from a future
            # deployment (print still works from the browser without the agent).
            message=gettext("وكيل الأجهزة غير متصل. يمكنك الطباعة من المتصفح أو تشغيل وكيل الأجهزة المحلي."),
            status_code=503,
        )
    except Exception as e:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("pos hardware agent status failed: %s", e, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=500,
        )


@pos_bp.route("/api/hardware/open-drawer", methods=["POST"])
@login_required
@permission_required("manage_sales")
def hardware_open_drawer():
    """فتح درج النقود عبر وكيل الأجهزة — نفس بوابة التفويض والتدقيق في api_drawer_open."""
    payload = request.get_json(silent=True) or {}
    session = get_active_session(current_user)
    if not session:
        if get_paused_session(current_user):
            return _paused_session_error_response()
        return error_response(message=gettext("لا توجد جلسة كاشير مفتوحة."), status_code=403)
    token_error = _require_session_token(session, payload)
    if token_error:
        return token_error

    try:
        with atomic_transaction("pos_hardware_drawer_open"):
            supervisor_id = PosOverrideService.require_permission_or_override(
                user=current_user,
                action="no_sale_drawer",
                override_token=payload.get("override_token"),
            )
            LoggingCore.log_audit(
                "pos_no_sale_drawer",
                "pos",
                session.id,
                {
                    "session_id": session.id,
                    "reason": (payload.get("reason") or "").strip(),
                    "cashier_user_id": current_user.id,
                    "supervisor_user_id": supervisor_id,
                    "channel": "hardware_agent",
                },
                severity="high",
            )
            log_pos_fraud_signal(
                "drawer_open",
                user_id=current_user.id,
                session_id=session.id,
                branch_id=session.branch_id,
                details={
                    "reason": (payload.get("reason") or "").strip(),
                    "supervisor_user_id": supervisor_id,
                    "channel": "hardware_agent",
                },
            )
    except PosOverrideError as exc:
        log_security(
            f"Drawer open denied via hardware agent: {exc}",
            tenant_id=session.tenant_id,
            event="drawer_open_denied",
            session_id=session.id,
            cashier_user_id=current_user.id,
            channel="hardware_agent",
        )
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("pos hardware session failed: %s", exc, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=403,
        )

    try:
        body = request.get_data()
        resp = requests.post(
            f"{_HARDWARE_AGENT_URL}/open-drawer",
            data=body,
            headers={"Content-Type": "application/json"},
            timeout=5,
            verify=True,
        )
        result = resp.json()
        return success_response(data=result, status_code=resp.status_code)
    except requests.RequestException:
        log_hardware(
            "POS hardware agent unreachable on open-drawer",
            tenant_id=session.tenant_id,
            event="hardware_agent_unreachable",
            agent_operation="open-drawer",
            session_id=session.id,
        )
        return error_response(message=gettext("وكيل الأجهزة غير متصل"), status_code=503)
    except Exception as e:
        # Governed: an untyped Exception echoed verbatim to an API client.
        current_app.logger.error("pos hardware agent call failed: %s", e, exc_info=True)
        return error_response(
            message=ErrorMessages.unexpected_error(),
            status_code=500,
        )


@pos_bp.route("/api/hardware/status")
@login_required
@permission_required("manage_sales")
def hardware_status():
    """حالة وكيل الأجهزة"""
    try:
        resp = requests.get(
            f"{_HARDWARE_AGENT_URL}/status",
            timeout=3,
            verify=True,
        )
        result = resp.json()
        return success_response(data=result)
    except requests.RequestException:
        return success_response(data={"status": "disconnected", "error": gettext("غير متصل")})
    except Exception as e:
        return success_response(data={"status": "error", "error": str(e)})


@pos_bp.route("/api/floors")
@login_required
@permission_required("manage_sales")
def api_floors():
    from models import PosFloor

    floors = tenant_query(PosFloor).order_by(PosFloor.sort_order).all()
    return success_response(
        data=[
            {
                "id": f.id,
                "name": f.name_ar or f.name,
                "sort_order": f.sort_order,
                "table_count": f.tables.filter_by(is_active=True).count(),
            }
            for f in floors
        ]
    )


@pos_bp.route("/api/tables")
@login_required
@permission_required("manage_sales")
def api_tables():
    """All active tables across floors — powers the dine-in table selector."""
    from models import PosTable

    tables = tenant_query(PosTable).filter_by(is_active=True).order_by(PosTable.sort_order).all()
    return success_response(
        data=[
            {
                "id": t.id,
                "label": t.label,
                "capacity": t.capacity,
                "status": t.status,
                "floor_name": (t.floor.name_ar or t.floor.name) if getattr(t, "floor", None) else "",
            }
            for t in tables
        ]
    )


@pos_bp.route("/api/floors/create", methods=["POST"])
@login_required
@permission_required("manage_sales")
def api_floor_create():
    payload = request.get_json(silent=True) or {}
    name = (payload.get("name") or "").strip()
    name_ar = (payload.get("name_ar") or "").strip()
    if not name:
        return error_response(message=gettext("اسم الطابق مطلوب"), status_code=400)
    tid = get_active_tenant_id(current_user)
    from services.pos_write_service import PosWriteService

    floor = PosWriteService.create_floor(tenant_id=cast(int, tid), name=name, name_ar=name_ar)
    with atomic_transaction("pos_floor_create"):
        db.session.flush()
    return success_response(data={"floor_id": floor.id})


@pos_bp.route("/api/floors/<int:floor_id>/tables")
@login_required
@permission_required("manage_sales")
def api_floor_tables(floor_id):
    from models import PosFloor, PosTable

    floor = tenant_query(PosFloor).filter_by(id=floor_id).first()
    if not floor:
        return error_response(message=gettext("الطابق غير موجود"), status_code=404)
    tables = tenant_query(PosTable).filter_by(floor_id=floor_id, is_active=True).order_by(PosTable.sort_order).all()
    return success_response(
        data=[
            {
                "id": t.id,
                "label": t.label,
                "capacity": t.capacity,
                "pos_x": t.pos_x,
                "pos_y": t.pos_y,
                "shape": t.shape,
                "status": t.status,
            }
            for t in tables
        ]
    )


@pos_bp.route("/api/tables/create", methods=["POST"])
@login_required
@permission_required("manage_sales")
def api_table_create():
    from models import PosFloor

    payload = request.get_json(silent=True) or {}
    floor_id = payload.get("floor_id")
    label = (payload.get("label") or "").strip()
    if not floor_id or not label:
        return error_response(message=gettext("الطابق والتسمية مطلوبان"), status_code=400)
    tid = get_active_tenant_id(current_user)
    floor = tenant_query(PosFloor).filter_by(id=floor_id).first()
    if not floor:
        return error_response(message=gettext("الطابق غير موجود"), status_code=404)
    from services.pos_write_service import PosWriteService

    table = PosWriteService.create_table(
        tenant_id=cast(int, tid),
        floor_id=floor_id,
        name=label,
        seats=payload.get("capacity", 4),
        pos_x=payload.get("pos_x", 0),
        pos_y=payload.get("pos_y", 0),
    )
    with atomic_transaction("pos_table_create"):
        db.session.flush()
    return success_response(data={"table_id": table.id})


@pos_bp.route("/api/tables/<int:table_id>/status", methods=["POST"])
@login_required
@permission_required("manage_sales")
def api_table_update_status(table_id):
    from models import PosTable

    table = tenant_query(PosTable).filter_by(id=table_id).first()
    if not table:
        return error_response(message=gettext("الطاولة غير موجودة"), status_code=404)
    payload = request.get_json(silent=True) or {}
    new_status = payload.get("status", "")
    if new_status not in ("free", "occupied", "reserved"):
        return error_response(message=gettext("حالة غير صالحة"), status_code=400)
    with atomic_transaction("pos_table_status"):
        table.status = new_status
    return success_response()


@pos_bp.route("/api/tables/<int:table_id>/assign", methods=["POST"])
@login_required
@permission_required("manage_sales")
def api_table_assign(table_id):
    from models import PosTable

    tid = get_active_tenant_id(current_user)
    table = tenant_query(PosTable).filter_by(id=table_id).first()
    if not table:
        return error_response(message=gettext("الطاولة غير موجودة"), status_code=404)
    payload = request.get_json(silent=True) or {}
    sale_id = payload.get("sale_id")
    if not sale_id:
        return error_response(message=gettext("رقم الفاتورة مطلوب"), status_code=400)
    from models import Sale

    sale = tenant_query(Sale).filter(Sale.id == sale_id).first()
    if sale is None:
        return error_response(message=gettext("الفاتورة غير موجودة"), status_code=404)
    from services.pos_write_service import PosWriteService

    PosWriteService.create_table_order_model(
        tenant_id=cast(int, tid),
        table_id=table_id,
        sale_id=sale.id,
        guest_count=payload.get("guest_count", 1),
    )
    with atomic_transaction("pos_table_assign"):
        table.status = "occupied"
        db.session.flush()
    return success_response()
