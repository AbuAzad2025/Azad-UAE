"""Monitoring, API keys, and error audit routes for the owner blueprint."""

import ipaddress
import json
import logging
from datetime import UTC, datetime

from flask_babel import gettext

from services.logging_core import LoggingCore
from services.owner_ops_service import OwnerOpsService
from utils.db_safety import atomic_transaction
from utils.error_messages import safe_error

from .common import (
    APIKey,
    SystemSettings,
    current_user,
    db,
    flash,
    get_active_tenant_id,
    owner_bp,
    owner_required,
    redirect,
    render_template,
    request,
    safe_redirect_target,
    url_for,
)
from .shared import (
    _invalidate_owner_changes,
    _mask_api_key,
)

logger = logging.getLogger(__name__)


@owner_bp.route("/system-health")
@owner_required
def system_health():
    """فحص صحة النظام — للمالك فقط"""
    from services.health_service import HealthCheckService

    try:
        health_data = HealthCheckService.get_health_data()
        # The page used to show a hardcoded "healthy" banner while the real
        # full check lived in the service. Run it and surface the derived
        # overall status alongside the dashboard metrics.
        full_check = HealthCheckService.run_full_health_check()
        health_data["overall_status"] = full_check.get("overall_status", "unknown")
        return render_template(
            "owner/system_health.html",
            health=health_data,
            full_check=full_check,
            overall_status=full_check.get("overall_status", "unknown"),
        )
    except Exception as e:
        flash(gettext(f"خطأ في تحميل معلومات النظام: {safe_error(e, context=__name__)}"), "danger")
        return redirect(url_for("owner.dashboard"))


@owner_bp.route("/activity-monitor")
@owner_required
def activity_monitor():
    from services.logging_core import LoggingCore

    ctx = LoggingCore.get_activity_context(None, None)

    return render_template(
        "owner/activity_monitor.html",
        recent_audits=ctx["recent_audits"],
        active_users=ctx["active_users"],
        recent_sales=ctx["recent_sales"],
        stats=ctx["stats"],
    )


@owner_bp.route("/login-history")
@owner_required
def login_history():
    page = request.args.get("page", 1, type=int)
    user_filter = request.args.get("user_id", type=int)
    success_filter = request.args.get("success")
    tid = get_active_tenant_id(current_user)

    # LoginHistory has no tenant_id, so scoping joins with User happen in the service
    pagination = OwnerOpsService.login_history_pagination(page, tid, user_filter, success_filter)

    # Users list for filter dropdown, scoped by tenant
    users = OwnerOpsService.login_history_users(tid)

    # Stats: base queries scoped by tenant via User join
    stats = OwnerOpsService.login_history_stats(tid)

    return render_template(
        "owner/login_history.html",
        logins=pagination.items,
        pagination=pagination,
        users=users,
        stats=stats,
        selected_user_id=user_filter,
        selected_success=success_filter or "",
    )


@owner_bp.route("/notifications")
@owner_required
def notifications_list():
    from services.notification_service import NotificationService

    return render_template(
        "owner/notifications.html",
        notifications=NotificationService.get_recent_notifications(100),
    )


@owner_bp.route("/notifications/<int:notification_id>/read", methods=["POST"])
@owner_required
def notification_mark_read(notification_id: int):
    from services.notification_service import NotificationService

    NotificationService.mark_as_read(notification_id, actor_id=current_user.id)
    flash(gettext("تم تحديث الإشعار."), "success")
    return redirect(url_for("owner.notifications_list"))


@owner_bp.route("/notifications/purge", methods=["POST"])
@owner_required
def notification_purge():
    from services.notification_service import NotificationService

    if (request.form.get("confirm_purge") or "").strip() != "PURGE NOTIFICATIONS":
        flash(gettext("⚠️ يلزم كتابة PURGE NOTIFICATIONS لتأكيد الحذف."), "warning")
        return redirect(url_for("owner.notifications_list"))
    cleared = NotificationService.purge(actor_id=current_user.id)
    flash(gettext(f"تم حذف {cleared} إشعار من الذاكرة (سجلات التدقيق محفوظة)."), "success")
    return redirect(url_for("owner.notifications_list"))


@owner_bp.route("/performance-metrics")
@owner_required
def performance_metrics():
    """مراقبة الأداء"""
    from services.logging_core import LoggingCore

    metrics = LoggingCore.get_performance_metrics_data()

    return render_template("owner/performance_metrics.html", metrics=metrics)


@owner_bp.route("/security-alerts")
@owner_required
def security_alerts():
    page = request.args.get("page", 1, type=int)
    severity_filter = request.args.get("severity")

    pagination = OwnerOpsService.security_alerts_pagination(page, severity_filter)
    stats = OwnerOpsService.security_alert_stats()

    return render_template(
        "owner/security_alerts.html",
        alerts=pagination.items,
        pagination=pagination,
        stats=stats,
        selected_severity=severity_filter or "",
    )


@owner_bp.route("/security-alerts/<int:id>/resolve", methods=["POST"])
@owner_required
def resolve_alert(**kwargs):
    record_id = kwargs.pop("id")
    alert = OwnerOpsService.get_security_alert_or_404(record_id)
    try:
        with atomic_transaction("resolve_alert"):
            alert.is_resolved = True
            alert.resolved_at = datetime.now(UTC)
            alert.resolved_by = current_user.id
    except Exception as e:
        flash(gettext(f"❌ خطأ في حل التنبيه: {safe_error(e, context=__name__)}"), "danger")
        return redirect(url_for("owner.security_alerts"))
    _invalidate_owner_changes()
    flash(gettext("✅ تم حل التنبيه الأمني"), "success")
    return redirect(url_for("owner.security_alerts"))


@owner_bp.route("/ip-whitelist", methods=["GET", "POST"])
@owner_required
def ip_whitelist():
    if request.method == "POST":
        ip_address = (request.form.get("ip_address") or "").strip()
        description = (request.form.get("description") or "").strip()

        # Validate before storing. This list is the owner's own IP gate, so a
        # junk entry is worse than a missing one: it reads as protection in the
        # UI while matching nothing, and a blank submission was previously stored
        # as {"ip": null}, leaving a permanent phantom row that shifts every
        # index-based delete after it.
        if not ip_address:
            flash(gettext("❌ عنوان IP مطلوب"), "danger")
            return redirect(url_for("owner.ip_whitelist"))
        try:
            ipaddress.ip_address(ip_address)
        except ValueError:
            flash(gettext("❌ عنوان IP غير صالح"), "danger")
            return redirect(url_for("owner.ip_whitelist"))

        settings = SystemSettings.get_current()
        raw = settings.owner_whitelist_ips
        # The column is db.Text, not db.JSON - the same shape this table uses for
        # custom_settings and notification_templates. Assigning a Python list of
        # dicts to it raised "can't adapt type 'dict'" inside the transaction, so
        # the row was rolled back and the owner was shown "added successfully"
        # for an entry that was never stored. The IP allowlist therefore did not
        # work at all. Serialise explicitly, and read defensively, since a
        # pre-existing row may hold anything.
        if isinstance(raw, list):
            whitelist = [e for e in raw if isinstance(e, dict)]
        elif raw:
            try:
                parsed = json.loads(raw)
                whitelist = [e for e in parsed if isinstance(e, dict)] if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                whitelist = []
        else:
            whitelist = []

        if any(str(entry.get("ip", "")).strip() == ip_address for entry in whitelist):
            flash(gettext("❌ العنوان موجود في القائمة بالفعل"), "warning")
            return redirect(url_for("owner.ip_whitelist"))

        try:
            with atomic_transaction("add_ip_whitelist"):
                whitelist.append({"ip": ip_address, "description": description})
                settings.owner_whitelist_ips = json.dumps(whitelist, ensure_ascii=False)
        except Exception as e:
            flash(gettext(f"❌ خطأ في إضافة IP: {safe_error(e, context=__name__)}"), "danger")
            return redirect(url_for("owner.ip_whitelist"))
        _invalidate_owner_changes()
        flash(gettext("✅ تم إضافة IP للقائمة البيضاء"), "success")
        return redirect(url_for("owner.ip_whitelist"))

    settings = SystemSettings.get_current()
    # Mirror of the write path: it stores json.dumps(...) because the column is
    # db.Text, so reading it back has to parse rather than hand the raw string to
    # the template. Iterating the string yields one character per "item", so
    # item.ip was undefined and the owner saw a table of blank rows - the gate
    # was enforcing entries they could not see or delete. Same defensive parse as
    # the add path, since a pre-existing row may hold anything.
    raw = settings.owner_whitelist_ips
    if isinstance(raw, list):
        whitelist = [e for e in raw if isinstance(e, dict)]
    elif raw:
        try:
            parsed = json.loads(raw)
            whitelist = [e for e in parsed if isinstance(e, dict)] if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            whitelist = []
    else:
        whitelist = []

    return render_template("owner/ip_whitelist.html", whitelist=whitelist)


@owner_bp.route("/ip-whitelist/<int:index>/delete", methods=["POST"])
@owner_required
def delete_ip_whitelist(index):
    settings = SystemSettings.get_current()
    raw = settings.owner_whitelist_ips

    # Same Text-column shape as the add path: a list here meant pop() then
    # assigning a list to a Text column, which raised and rolled back, so a
    # delete never removed anything either.
    if isinstance(raw, list):
        whitelist = [e for e in raw if isinstance(e, dict)]
    elif raw:
        try:
            parsed = json.loads(raw)
            whitelist = [e for e in parsed if isinstance(e, dict)] if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            whitelist = []
    else:
        whitelist = []

    if 0 <= index < len(whitelist):
        try:
            with atomic_transaction("delete_ip_whitelist"):
                whitelist.pop(index)
                settings.owner_whitelist_ips = json.dumps(whitelist, ensure_ascii=False)
        except Exception as e:
            flash(gettext(f"❌ خطأ في حذف IP: {safe_error(e, context=__name__)}"), "danger")
            return redirect(url_for("owner.ip_whitelist"))
        _invalidate_owner_changes()
        flash(gettext("✅ تم حذف IP من القائمة البيضاء"), "success")

    return redirect(url_for("owner.ip_whitelist"))


@owner_bp.route("/api-keys", methods=["GET", "POST"])
@owner_required
def api_keys():
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        service = (request.form.get("service") or "").strip()

        # Both fields identify the credential later. A key stored with neither is
        # unattributable in the audit log and unrecognisable in the listing, which
        # is how credentials end up alive long after the thing they were for is
        # gone. Refused rather than defaulted, because a made-up service name is
        # worse than none - it reads as a real classification.
        if not name:
            flash(gettext("❌ اسم المفتاح مطلوب"), "danger")
            return redirect(url_for("owner.api_keys"))
        if not service:
            flash(gettext("❌ الخدمة مطلوبة"), "danger")
            return redirect(url_for("owner.api_keys"))

        scope = (request.form.get("scope") or "write").strip().lower()
        if scope not in ("read", "write"):
            flash(gettext("❌ نطاق المفتاح غير صالح"), "danger")
            return redirect(url_for("owner.api_keys"))

        tenant_id = request.form.get("tenant_id", type=int)
        # A payment-vault key is only useful — and only accepted — when it is
        # bound to a tenant. Owner-created keys used to be platform-wide by
        # default, which made them unusable for the vault API and dangerous
        # anywhere a NULL tenant was treated as "all tenants".
        if service == "payment_vault":
            if tenant_id is None:
                tenant_id = get_active_tenant_id(current_user)
            if tenant_id is None:
                flash(gettext("❌ يجب ربط مفتاح الخزينة بمستأجر"), "danger")
                return redirect(url_for("owner.api_keys"))

        key = APIKey(
            name=name,
            key=APIKey.generate_key(),
            service=service,
            scope=scope,
            tenant_id=tenant_id,
            created_by=current_user.id,
        )

        try:
            with atomic_transaction("create_api_key"):
                db.session.add(key)
        except Exception as e:
            flash(gettext(f"❌ خطأ في إنشاء المفتاح: {safe_error(e, context=__name__)}"), "danger")
            return redirect(url_for("owner.api_keys"))
        _invalidate_owner_changes()
        # Show the full key exactly once, here at creation. Every other
        # surface masks it; without this flash the generated key could
        # never be retrieved and the credential would be unusable.
        flash(
            gettext(f"✅ تم إنشاء API Key: {key.key} — انسخه الآن، لن يُعرض كاملاً مرة أخرى"),
            "success",
        )
        return redirect(url_for("owner.api_keys"))

    keys = OwnerOpsService.list_api_keys()

    return render_template("owner/api_keys.html", keys=keys, mask_api_key=_mask_api_key)


@owner_bp.route("/api-keys/<int:id>/toggle", methods=["POST"])
@owner_required
def toggle_api_key(**kwargs):
    record_id = kwargs.pop("id")
    key = OwnerOpsService.get_api_key_or_404(record_id)
    try:
        with atomic_transaction("toggle_api_key"):
            key.is_active = not key.is_active
    except Exception as e:
        flash(gettext(f"❌ خطأ في تحديث المفتاح: {safe_error(e, context=__name__)}"), "danger")
        return redirect(url_for("owner.api_keys"))
    _invalidate_owner_changes()
    status = gettext("تفعيل") if key.is_active else gettext("تعطيل")
    flash(gettext(f"✅ تم {status} API Key"), "success")
    return redirect(url_for("owner.api_keys"))


# Tenant Management — full control for the owner


@owner_bp.route("/error-audit-logs")
@owner_required
def error_audit_logs():
    """Owner view of all system errors with classification."""
    category = request.args.get("category", "").strip()
    level = request.args.get("level", "").strip()
    is_resolved = request.args.get("resolved", "")
    source = request.args.get("source", "").strip()
    from_date = request.args.get("from_date", "").strip()
    to_date = request.args.get("to_date", "").strip()
    search = request.args.get("search", "").strip()
    page = request.args.get("page", 1, type=int)
    per_page = 50

    items, pagination, categories, levels, sources, stats = LoggingCore.get_error_logs(
        category, level, is_resolved, source, from_date, to_date, search, page, per_page
    )

    user_ids = {log.user_id for log in items if log.user_id}
    user_map = {}
    for u in OwnerOpsService.get_users_by_ids(list(user_ids)):
        user_map[u.id] = u.get_display_name() or u.username or f"User #{u.id}"

    error_log_data = {}
    for log in items:
        error_log_data[str(log.id)] = {
            "id": log.id,
            "category": log.category,
            "level": log.level,
            "source": log.source,
            "fingerprint": log.fingerprint or "",
            "occurrence_count": log.occurrence_count or 1,
            "first_seen_at": log.first_seen_at.isoformat() if log.first_seen_at else "",
            "last_seen_at": log.last_seen_at.isoformat() if log.last_seen_at else "",
            "request_id": log.request_id or "",
            "environment": log.environment or "",
            "app_version": log.app_version or "",
            "url": log.url or "",
            "method": log.method or "",
            "ip_address": log.ip_address or "",
            "user_id": log.user_id,
            "user_name": user_map.get(log.user_id, "") if log.user_id else "",
            "tenant_id": log.tenant_id,
            "is_resolved": bool(log.is_resolved),
            "message": log.message,
            "exception_type": log.exception_type or "",
            "stack_trace": log.stack_trace or "",
            "request_data": log.request_data if log.request_data else None,
        }

    return render_template(
        "owner/error_audit_logs.html",
        logs=items,
        error_log_data=error_log_data,
        pagination=pagination,
        categories=categories,
        levels=levels,
        sources=sources,
        selected_category=category,
        selected_level=level,
        selected_resolved=is_resolved,
        selected_source=source,
        from_date=from_date,
        to_date=to_date,
        search=search,
        stats=stats,
    )


@owner_bp.route("/error-audit-logs/<int:log_id>/resolve", methods=["POST"])
@owner_required
def resolve_error_log(log_id):
    """Mark an error as resolved."""
    note = request.form.get("note", "")
    try:
        with atomic_transaction("mark_error_resolved"):
            ok = LoggingCore.mark_error_resolved(log_id, current_user.id, note)
    except Exception:
        ok = False
    if ok:
        flash(gettext("تم تحديث حالة الخطأ."), "success")
    else:
        flash(gettext("فشل تحديث حالة الخطأ."), "danger")
    return redirect(safe_redirect_target(request.referrer, "owner.error_audit_logs"))


@owner_bp.route("/error-audit-logs/export")
@owner_required
def export_error_audit_logs():
    """Export error logs as JSON or plain text."""
    fmt = request.args.get("format", "json").lower().strip()
    category = request.args.get("category", "").strip()
    level = request.args.get("level", "").strip()
    is_resolved = request.args.get("resolved", "")
    source = request.args.get("source", "").strip()
    from_date = request.args.get("from_date", "").strip()
    to_date = request.args.get("to_date", "").strip()
    search = request.args.get("search", "").strip()

    try:
        payload, mimetype, filename = LoggingCore.export_error_logs(
            category, level, is_resolved, source, from_date, to_date, search, fmt
        )
        LoggingCore.log_audit(
            action="export_error_logs",
            table_name="error_audit_logs",
            record_id=None,
            changes={
                "actor_id": current_user.id,
                "format": fmt,
                "filters": {
                    "category": category,
                    "level": level,
                    "resolved": is_resolved,
                    "source": source,
                    "from_date": from_date,
                    "to_date": to_date,
                    "search": search,
                },
                "count": LoggingCore._last_export_count,
                "filename": filename,
            },
            severity="medium",
        )
        return (
            payload,
            200,
            {
                "Content-Type": mimetype,
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )
    except Exception:
        flash(gettext("صيغة التصدير غير مدعومة أو فشل التصدير."), "danger")
        return redirect(url_for("owner.error_audit_logs"))


@owner_bp.route("/error-audit-logs/clear", methods=["POST"])
@owner_required
def clear_error_audit_logs():
    """Clear *old* error logs only, with typed confirmation and an audit trail."""
    from datetime import UTC, datetime, timedelta

    confirmation = (request.form.get("confirm_clear") or "").strip()
    if confirmation != "DELETE ERROR LOGS":
        flash(gettext("⚠️ يلزم كتابة DELETE ERROR LOGS لتأكيد الحذف."), "warning")
        return redirect(url_for("owner.error_audit_logs"))

    days = min(max(request.form.get("days", 90, type=int) or 90, 1), 3650)
    cutoff = datetime.now(UTC) - timedelta(days=days)
    try:
        with atomic_transaction("clear_all_error_logs"):
            deleted = LoggingCore.clear_all_error_logs(cutoff=cutoff, actor_id=current_user.id)
        LoggingCore.log_audit(
            action="delete",
            table_name="error_audit_logs",
            record_id=None,
            changes={
                "actor_id": current_user.id,
                "days": days,
                "cutoff": cutoff.isoformat(),
                "deleted": deleted,
            },
            severity="high",
        )
        flash(gettext(f"✅ تم مسح {deleted} سجل خطأ أقدم من {days} يوماً"), "success")
    except Exception as e:
        flash(gettext(f"❌ فشل في مسح سجلات الأخطاء: {safe_error(e, context=__name__)}"), "danger")
    return redirect(url_for("owner.error_audit_logs"))


@owner_bp.route("/audit-logs/export")
@owner_required
def export_business_audit_logs():
    """Real, audited CSV export for the business audit-log page."""
    import csv
    import io

    from flask import Response

    from models import AuditLog

    action = (request.args.get("action") or "").strip()
    from_date = (request.args.get("from_date") or "").strip()
    to_date = (request.args.get("to_date") or "").strip()
    tenant_id = request.args.get("tenant_id", type=int)
    user_id = request.args.get("user", type=int)

    query = AuditLog.query
    if action:
        query = query.filter_by(action=action)
    if tenant_id:
        query = query.filter_by(tenant_id=tenant_id)
    if user_id:
        query = query.filter_by(user_id=user_id)
    if from_date:
        query = query.filter(AuditLog.created_at >= from_date)
    if to_date:
        query = query.filter(AuditLog.created_at <= f"{to_date} 23:59:59")
    rows = query.order_by(AuditLog.created_at.desc()).limit(10000).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["id", "tenant_id", "user_id", "action", "table_name", "record_id", "ip_address", "created_at", "changes"]
    )
    for log in rows:
        writer.writerow(
            [
                log.id,
                log.tenant_id,
                log.user_id,
                log.action,
                log.table_name,
                log.record_id,
                log.ip_address,
                log.created_at.isoformat() if log.created_at else "",
                json.dumps(log.changes or {}, ensure_ascii=False, default=str),
            ]
        )

    LoggingCore.log_audit(
        action="export",
        table_name="audit_logs",
        record_id=None,
        changes={
            "actor_id": current_user.id,
            "count": len(rows),
            "filters": {
                "action": action,
                "from_date": from_date,
                "to_date": to_date,
                "tenant_id": tenant_id,
                "user_id": user_id,
            },
        },
        severity="medium",
    )
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="audit_logs.csv"'},
    )
