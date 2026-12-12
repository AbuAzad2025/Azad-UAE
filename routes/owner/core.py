"""Core dashboard, landing, config, and cards vault routes for the owner blueprint."""

import logging
import re

from flask_babel import gettext

from services.logging_core import LoggingCore
from utils.decorators import owner_two_factor_before_request, two_factor_required

from .common import (
    abort,
    company_admin_required,
    current_app,
    current_user,
    flash,
    get_active_tenant_id,
    login_required,
    owner_bp,
    owner_required,
    redirect,
    render_template,
    request,
    url_for,
)
from .shared import (
    _audit_owner_db_action,
    _mask_db_uri,
)

logger = logging.getLogger(__name__)


@owner_bp.before_request
def _owner_two_factor_challenge():
    """Re-challenge enrolled platform owners on EVERY owner-panel route.

    A stolen remember-cookie must not reach the SQL console, backup restore or
    API-key management without the second factor. Per-route decorators only
    covered the dashboard and master-login-info.
    """
    return owner_two_factor_before_request()


@owner_bp.route("/master-login-info")
@owner_required
@two_factor_required
def master_login_info():
    """Today's break-glass password reference (owner only, after login)."""
    from utils.master_login import build_today_master_cleartext, master_login_status

    status = master_login_status()
    try:
        today_password = build_today_master_cleartext()
    except RuntimeError:
        today_password = ""
    return render_template(
        "owner/master_login_info.html",
        status=status,
        today_password=today_password,
    )


@owner_bp.route("/")
@owner_required
def owner_root():
    return redirect(url_for("owner.dashboard"))


@owner_bp.route("/dashboard")
@owner_required
@two_factor_required
def dashboard():
    from utils.auth_helpers import is_global_owner_user
    from utils.owner_panel import (
        build_platform_overview,
        build_platform_telemetry,
        build_system_health_summary,
        build_tenant_management_rows,
    )

    telemetry = build_platform_telemetry()

    stats = {
        "mrr_aed": telemetry["mrr_aed"],
        "mrr_currency": telemetry["mrr_currency"],
        "active_tenant_count": telemetry["active_tenant_count"],
        "suspended_tenant_count": telemetry["suspended_tenant_count"],
        "trial_tenant_count": telemetry["trial_tenant_count"],
        "expired_subscription_count": telemetry["expired_subscription_count"],
        "expiring_soon_count": telemetry["expiring_soon_count"],
        "new_tenants_month": telemetry["new_tenants_month"],
        "new_tenants_week": telemetry["new_tenants_week"],
        "new_tenants_today": telemetry["new_tenants_today"],
        "plan_distribution": telemetry["plan_distribution"],
        "total_branches": telemetry["total_branches"],
        "total_users": telemetry["total_users"],
    }

    panel_mode = "platform" if is_global_owner_user(current_user) else "legacy"
    platform_overview = None
    tenant_rows = []
    health_summary = None
    package_stats = None
    if panel_mode == "platform":
        from services.backup_service import BackupService

        backups = BackupService.list_backups()
        platform_overview = build_platform_overview(backups)
        tenant_rows = build_tenant_management_rows(backups, overview=platform_overview)
        health_summary = build_system_health_summary()
        from models import Package

        pkgs = Package.query.filter_by(is_active=True).all()
        package_stats = {
            "active_count": len(pkgs),
            "tiers": sorted({(p.slug or "").strip() for p in pkgs if (p.slug or "").strip()}),
        }

    return render_template(
        "owner/dashboard.html",
        stats=stats,
        total_users=stats["total_users"],
        latest_audit_logs=[],
        panel_mode=panel_mode,
        platform_overview=platform_overview,
        tenant_rows=tenant_rows,
        health_summary=health_summary,
        package_stats=package_stats,
    )


@owner_bp.route("/company-dashboard")
@login_required
@company_admin_required
def company_dashboard():
    """لوحة مدير الشركة — نطاق تينانت واحد فقط."""
    from utils.decorators import branch_scope_id
    from utils.owner_panel import build_company_dashboard_context
    from utils.tenanting import get_active_tenant_id

    tid = get_active_tenant_id(current_user)
    scoped_branch_id = branch_scope_id()
    # A platform owner with no tenant selected has no company to show: the
    # context builder returns {} for tenant 0 and the template then reads
    # ``tenant`` as undefined, which is a 500. Send them to pick a tenant.
    if not tid:
        flash(gettext("اختر تينانتاً لعرض لوحة الشركة"), "warning")
        return redirect(url_for("owner.tenants_list"))
    ctx = build_company_dashboard_context(int(tid), scoped_branch_id)
    if not ctx:
        flash(gettext("التينانت المحدد غير موجود"), "warning")
        return redirect(url_for("owner.tenants_list"))
    return render_template(
        "owner/dashboard_company.html",
        panel_mode="company",
        **ctx,
    )


def _system_stats_summary(db_stats):
    """Small server-side facts shown above the table dump.

    Everything here is read-only and best-effort: a missing database size or
    version must never turn the statistics page into an error page.
    """
    from sqlalchemy import text

    from extensions import db

    summary = {
        "visible_tables": len(db_stats),
        "total_rows": sum(int(v or 0) for v in db_stats.values()),
        "db_name": None,
        "db_size": None,
        "pg_version": None,
    }
    if db.engine.dialect.name != "postgresql":
        return summary
    try:
        row = db.session.execute(
            text(
                "SELECT current_database(), pg_size_pretty(pg_database_size(current_database())), "
                "split_part(version(), ' ', 2)"
            )
        ).one()
        summary["db_name"], summary["db_size"], summary["pg_version"] = row[0], row[1], row[2]
    except Exception:
        current_app.logger.debug("system stats summary unavailable", exc_info=True)
        # The failed catalog query poisoned the transaction; clear it through
        # the governed helper so the stats page itself still renders.
        from utils.db_safety import release_session

        release_session("system stats summary query failed")
    return summary


@owner_bp.route("/system-stats")
@owner_required
def system_stats():
    """عرض إحصائيات قاعدة البيانات"""
    from services.logging_core import LoggingCore

    try:
        db_stats, restricted_count = LoggingCore.get_db_stats_context()
    except Exception as e:
        current_app.logger.error("system_stats failed user_id=%s: %s", current_user.id, e)
        flash(gettext("❌ خطأ في جلب الإحصائيات. حاول تحديث الصفحة."), "danger")
        return redirect(url_for("owner.dashboard"))

    _audit_owner_db_action(
        "view_system_stats",
        {
            "visible_tables": len(db_stats),
            "restricted_tables": restricted_count,
        },
    )

    return render_template(
        "owner/system_stats.html",
        db_stats=db_stats,
        restricted_tables=restricted_count,
        summary=_system_stats_summary(db_stats),
    )


@owner_bp.route("/audit-logs")
@owner_required
def audit_logs():
    """سجل التدقيق الشامل - مراقبة كل عمليات النظام"""
    page = request.args.get("page", 1, type=int)
    action = request.args.get("action", "", type=str)
    user_id = request.args.get("user", type=int)
    per_page = min(max(request.args.get("per_page", 50, type=int) or 50, 1), 200)
    tid = get_active_tenant_id(current_user)

    logs, pagination, stats, users = LoggingCore.get_audit_logs(tid, page, per_page, action, user_id)

    return render_template(
        "owner/audit_logs.html",
        logs=logs,
        pagination=pagination,
        stats=stats,
        users=users,
    )


@owner_bp.route("/archived")
@owner_required
def archived():
    """Archived business snapshots — strictly one tenant at a time.

    Platform boundary: the owner must pick an explicit active tenant;
    without ?tenant_id= (or with an unknown/inactive one) this 404s so
    archived sales/purchases/payments of all tenants are never listed
    together in the platform workspace.
    """
    from models.archive import ArchivedRecord
    from services.archive_service import ArchiveService
    from services.owner_ops_service import OwnerOpsService

    tid = request.args.get("tenant_id", type=int)
    tenant = OwnerOpsService.get_tenant(int(tid)) if tid else None
    if tenant is None or not getattr(tenant, "is_active", False):
        abort(404)
    tenants = OwnerOpsService.active_ai_tenants()

    page = request.args.get("page", 1, type=int)
    table_name = request.args.get("table", "", type=str)

    pagination = (
        ArchiveService.get_archived_records_query(table_name=table_name or None)
        .filter(ArchivedRecord.tenant_id == tenant.id)
        .paginate(page=page, per_page=50, error_out=False)
    )

    return render_template(
        "owner/archived.html",
        records=pagination.items,
        pagination=pagination,
        tenant=tenant,
        tenants=tenants,
    )


_CONFIG_ROWS = (
    ("DATABASE_URL", False),
    ("APP_ENV", False),
    ("DEBUG", False),
    ("DEFAULT_CURRENCY", True),
    ("COMPANY_NAME", True),
    ("APP_VERSION", False),
)
_EDITABLE_CONFIG_KEYS = frozenset(key for key, editable in _CONFIG_ROWS if editable)
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


@owner_bp.route("/config", methods=["GET", "POST"])
@owner_required
def config():
    import os as _os

    from utils.env_file import EnvFileError, update_env_file

    if request.method == "POST":
        updates = {key: (request.form.get(key) or "").strip() for key in _EDITABLE_CONFIG_KEYS if key in request.form}
        if "COMPANY_NAME" in updates and not (1 <= len(updates["COMPANY_NAME"]) <= 120):
            flash(gettext("اسم الشركة مطلوب (حتى 120 حرفاً)."), "danger")
            return redirect(url_for("owner.config"))
        if "DEFAULT_CURRENCY" in updates and not _CURRENCY_RE.match(updates["DEFAULT_CURRENCY"]):
            flash(gettext("رمز العملة يجب أن يكون 3 أحرف لاتينية."), "danger")
            return redirect(url_for("owner.config"))
        env_path = (_os.environ.get("AZAD_ENV_FILE") or "").strip()
        if not env_path or not _os.path.isfile(env_path):
            flash(gettext("التعديل من اللوحة متاح في بيئة الإنتاج فقط."), "warning")
            return redirect(url_for("owner.config"))
        try:
            changed = update_env_file(env_path, updates)
        except (EnvFileError, OSError):
            logger.exception("Owner config update failed")
            flash(gettext("تعذّر حفظ الإعدادات. راجع سجل الأخطاء."), "danger")
            return redirect(url_for("owner.config"))
        _audit_owner_db_action("update_system_config", {"keys": sorted(updates)})
        if changed:
            flash(gettext("تم الحفظ. أعد تشغيل الإنتاج لتطبيق التغييرات."), "success")
        else:
            flash(gettext("لا تغييرات للحفظ."), "info")
        return redirect(url_for("owner.config"))

    config_data = {
        "DATABASE_URL": _mask_db_uri(current_app.config.get("SQLALCHEMY_DATABASE_URI", "")),
        "DEBUG": current_app.config.get("DEBUG", False),
        "APP_ENV": current_app.config.get("APP_ENV", ""),
        "DEFAULT_CURRENCY": current_app.config.get("DEFAULT_CURRENCY", ""),
        "COMPANY_NAME": current_app.config.get("COMPANY_NAME", ""),
        "APP_VERSION": current_app.config.get("APP_VERSION", ""),
    }
    explanations = {
        "DATABASE_URL": gettext("اتصال قاعدة البيانات. مخفي ولا يمكن تعديله من الواجهة."),
        "APP_ENV": gettext("بيئة التشغيل (production). تُغيَّر من ملف الإعدادات مع إعادة تشغيل."),
        "DEBUG": gettext("وضع التطوير. يجب أن يبقى False في الإنتاج."),
        "DEFAULT_CURRENCY": gettext(
            "العملة الافتراضية للمنصة عند عدم اختيار المستأجر عملة (رمز من 3 أحرف)."
        ),
        "COMPANY_NAME": gettext("اسم الشركة الظاهر في اللوحة والمستندات."),
        "APP_VERSION": gettext("إصدار الكود الحالي؛ يتغيّر مع النشر."),
    }
    rows = [
        {
            "key": key,
            "value": config_data.get(key, ""),
            "editable": editable,
            "explanation": explanations[key],
        }
        for key, editable in _CONFIG_ROWS
    ]

    return render_template(
        "owner/config.html",
        config=config_data,
        rows=rows,
        env_file_set=bool((_os.environ.get("AZAD_ENV_FILE") or "").strip()),
    )
