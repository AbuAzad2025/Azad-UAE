"""Owner AI-training routes — browser-based memory management per tenant."""

import logging

from flask_babel import gettext
from flask_login import current_user

from services.ai_training_service import (
    add_qa,
    count_memories,
    delete_memory,
    list_memories,
    submit_correction,
    toggle_memory,
)
from services.owner_ops_service import OwnerOpsService
from utils.db_safety import atomic_transaction
from utils.error_messages import safe_error

from .common import (
    abort,
    flash,
    owner_bp,
    owner_required,
    redirect,
    render_template,
    request,
    url_for,
)

logger = logging.getLogger(__name__)


def _resolve_training_tenant():
    """Validate the ?tenant_id= parameter against active tenants."""
    tid = request.args.get("tenant_id", type=int) or request.form.get("tenant_id", type=int)
    if not tid:
        return None
    tenant = OwnerOpsService.get_tenant(int(tid))
    if not tenant or not getattr(tenant, "is_active", False):
        abort(404)
    return tenant


def _redirect_back(tenant_id):
    return redirect(url_for("owner.ai_training", tenant_id=tenant_id))


@owner_bp.route("/ai-training")
@owner_required
def ai_training():
    """Owner training dashboard — memory table, Q&A form, corrections."""
    tenant = _resolve_training_tenant()
    tenants = OwnerOpsService.active_ai_tenants()
    memories = []
    stats = {"total": 0, "active": 0, "corrected": 0}
    if tenant is not None:
        search = request.args.get("q", "")
        category = request.args.get("category", "")
        show_all = request.args.get("show_all") == "1"
        memories = list_memories(tenant.id, search=search, category=category, include_inactive=show_all)
        stats = count_memories(tenant.id)
    return render_template(
        "owner/ai_training.html",
        tenant=tenant,
        tenants=tenants,
        memories=memories,
        stats=stats,
        show_all=(request.args.get("show_all") == "1"),
        category=request.args.get("category", ""),
    )


@owner_bp.route("/ai-training/qa", methods=["POST"])
@owner_required
def ai_training_qa():
    """Add or refresh one tenant-scoped Q&A pair."""
    tenant = _resolve_training_tenant()
    if tenant is None:
        abort(404)
    try:
        with atomic_transaction("ai_training_qa"):
            add_qa(
                request.form.get("question", ""),
                request.form.get("answer", ""),
                request.form.get("category", "general"),
                tenant.id,
            )
        flash(gettext("تم حفظ الزوج التدريبي بنجاح."), "success")
    except ValueError as exc:
        flash(safe_error(exc, context=__name__), "danger")
    except Exception:
        logger.exception("Owner AI training QA failed")
        flash(gettext("تعذر حفظ الزوج التدريبي."), "danger")
    return _redirect_back(tenant.id)


@owner_bp.route("/ai-training/<int:memory_id>/toggle", methods=["POST"])
@owner_required
def ai_training_toggle(memory_id):
    """Activate or deactivate one memory row (ownership-checked)."""
    tenant = _resolve_training_tenant()
    if tenant is None:
        abort(404)
    try:
        active = request.form.get("active") == "1"
        with atomic_transaction("ai_training_toggle"):
            toggle_memory(memory_id, tenant.id, active)
        flash(gettext("تم تحديث حالة الذاكرة."), "success")
    except Exception:
        logger.exception("Owner AI training toggle failed")
        flash(gettext("تعذر تحديث الذاكرة."), "danger")
    return _redirect_back(tenant.id)


@owner_bp.route("/ai-training/<int:memory_id>/delete", methods=["POST"])
@owner_required
def ai_training_delete(memory_id):
    """Delete one memory row permanently (ownership-checked)."""
    from werkzeug.exceptions import NotFound

    tenant = _resolve_training_tenant()
    if tenant is None:
        abort(404)
    try:
        with atomic_transaction("ai_training_delete"):
            delete_memory(memory_id, tenant.id)
        flash(gettext("تم حذف الذاكرة نهائياً."), "success")
    except NotFound:
        flash(gettext("الذاكرة غير موجودة أو لا تنتمي لهذا المستأجر."), "warning")
    except Exception:
        logger.exception("Owner AI training delete failed")
        flash(gettext("تعذر حذف الذاكرة."), "danger")
    return _redirect_back(tenant.id)


@owner_bp.route("/ai-training/learn-tenant", methods=["POST"])
@owner_required
def ai_training_learn_tenant():
    """Collect aggregate facts from the tenant's own data into its memories."""
    from services.tenant_learning_service import learn_from_tenant_data

    tenant = _resolve_training_tenant()
    if tenant is None:
        abort(404)
    try:
        with atomic_transaction("ai_training_learn_tenant"):
            result = learn_from_tenant_data(tenant.id)
        flash(
            gettext("تم تعلّم %(n)d معلومة من بيانات الشركة.", n=result["written"]),
            "success",
        )
    except Exception:
        logger.exception("Owner AI training tenant learning failed")
        flash(gettext("تعذر التعلّم من بيانات الشركة."), "danger")
    return _redirect_back(tenant.id)


@owner_bp.route("/ai-training/learn-web", methods=["POST"])
@owner_required
def ai_training_learn_web():
    """Learn one topic from the web into the tenant's memories (manual)."""
    from services.tenant_learning_service import learn_from_web

    tenant = _resolve_training_tenant()
    if tenant is None:
        abort(404)
    topic = (request.form.get("topic") or "").strip()
    try:
        with atomic_transaction("ai_training_learn_web"):
            result = learn_from_web(topic, tenant.id, request.form.get("lang") or "ar")
        if result.get("ok"):
            flash(
                gettext('تم تعلّم "%(topic)s" من الإنترنت (%(n)d حرف).', topic=result["topic"], n=result["chars"]),
                "success",
            )
        else:
            flash(gettext("تعذر التعلّم من الإنترنت: %(reason)s", reason=result.get("error")), "warning")
    except Exception:
        logger.exception("Owner AI training web learning failed")
        flash(gettext("تعذر التعلّم من الإنترنت."), "danger")
    return _redirect_back(tenant.id)


@owner_bp.route("/ai-training/correct", methods=["POST"])
@owner_required
def ai_training_correct():
    """Submit an owner correction for a wrong assistant answer."""
    tenant = _resolve_training_tenant()
    if tenant is None:
        abort(404)
    try:
        with atomic_transaction("ai_training_correct"):
            submit_correction(
                request.form.get("question", ""),
                request.form.get("correct_answer", ""),
                tenant.id,
                current_user.id,
            )
        flash(gettext("تم حفظ التصحيح وسيستخدمه المساعد."), "success")
    except ValueError as exc:
        flash(safe_error(exc, context=__name__), "danger")
    except Exception:
        logger.exception("Owner AI training correction failed")
        flash(gettext("تعذر حفظ التصحيح."), "danger")
    return _redirect_back(tenant.id)
