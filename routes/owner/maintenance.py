"""Maintenance routes for the Owner Dashboard."""

from flask_babel import gettext

from services.logging_core import LoggingCore
from services.maintenance_service import (
    fix_cost_centers_index_api,
    rebuild_gl_tree_api,
)
from utils.db_safety import atomic_transaction

from .common import (
    current_app,
    error_response,
    owner_bp,
    owner_required,
    request,
    success_response,
)


@owner_bp.route("/maintenance/fix-cost-centers", methods=["POST"])
@owner_required
def maintenance_fix_cost_centers():
    """إصلاح فهارس مراكز التكلفة وإزالة السجلات المهجورة (NULL tenant_id)"""
    confirm = request.form.get("confirm")
    if confirm != "FIX_COST_CENTERS":
        return error_response(
            message=gettext("يجب كتابة FIX_COST_CENTERS للتأكيد"),
            status_code=400,
        )

    try:
        with atomic_transaction("fix_cost_centers"):
            result = fix_cost_centers_index_api()

        LoggingCore.log_audit(
            "fix_cost_centers",
            "system_maintenance",
            0,
            {"status": "completed", "result": str(result)},
        )
        return success_response(message=gettext("✅ تم إصلاح فهارس مراكز التكلفة بنجاح"))
    except Exception as e:
        current_app.logger.error("maintenance_fix_cost_centers failed: %s", e)
        LoggingCore.log_error(
            message=f"fix_cost_centers failed: {e}",
            category="MAINTENANCE",
            level="ERROR",
            source="routes.owner.maintenance_fix_cost_centers",
            exception=e,
        )
        return error_response(message=gettext("حدث خطأ أثناء عملية الصيانة — راجع سجل الأخطاء"), status_code=500)


@owner_bp.route("/maintenance/rebuild-gl-tree", methods=["POST"])
@owner_required
def maintenance_rebuild_gl_tree():
    """إعادة بناء شجرة الحسابات المحاسبية لجميع المستأجرين"""
    confirm = request.form.get("confirm")
    if confirm != "REBUILD_GL_TREE":
        return error_response(
            message=gettext("يجب كتابة REBUILD_GL_TREE للتأكيد"),
            status_code=400,
        )

    cleanup_extra = request.form.get("cleanup_extra") == "on"

    try:
        with atomic_transaction("rebuild_gl_tree"):
            result = rebuild_gl_tree_api(cleanup_extra=cleanup_extra)

        LoggingCore.log_audit(
            "rebuild_gl_tree",
            "system_maintenance",
            0,
            {"cleanup_extra": cleanup_extra, "result": result},
        )
        total_created = sum(t.get("created", 0) for t in result.get("tenants", []))
        total_updated = sum(t.get("updated", 0) for t in result.get("tenants", []))
        return success_response(
            message=gettext(f"✅ تم إعادة بناء شجرة الحسابات - تمت إضافة {total_created} وتحديث {total_updated} حساب"),
            data={"result": result},
        )
    except Exception as e:
        current_app.logger.error("maintenance_rebuild_gl_tree failed: %s", e)
        LoggingCore.log_error(
            message=f"rebuild_gl_tree failed: {e}",
            category="MAINTENANCE",
            level="ERROR",
            source="routes.owner.maintenance_rebuild_gl_tree",
            exception=e,
        )
        return error_response(message=gettext("حدث خطأ أثناء عملية الصيانة — راجع سجل الأخطاء"), status_code=500)














