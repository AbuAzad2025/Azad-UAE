"""Owner Advanced AI-Training routes — file upload, progress dashboard, analytics."""

import logging
import os

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user

from services.advanced_trainer import AdvancedTrainer
from services.owner_ops_service import OwnerOpsService
from services.training_importer import training_importer
from services.training_progress import (
    get_concept_details,
    get_knowledge_graph_relationships,
    get_learning_velocity,
    get_training_health_report,
    get_training_metrics,
    get_training_progress,
)
from utils.db_safety import atomic_transaction
from utils.helpers import save_uploaded_file

from .common import (
    owner_bp,
    owner_required,
)

logger = logging.getLogger(__name__)

UPLOAD_FOLDER = "uploads/training"
# Directory is provisioned by app/bootstrap.py at startup. Creating it here ran a
# filesystem side effect at import time, which fails whenever the process is
# started from a read-only working directory.

ALLOWED_EXTENSIONS = {".json", ".xlsx", ".xls"}


def _resolve_training_tenant():
    """Validate the ?tenant_id= parameter against active tenants."""
    tid = request.args.get("tenant_id", type=int) or request.form.get("tenant_id", type=int)
    if not tid:
        # The platform owner is the developer: no tenant surface is hidden.
        # With no explicit tenant, use the first active one.
        from utils.auth_helpers import is_global_owner_user

        if is_global_owner_user(current_user):
            tenants = OwnerOpsService.active_ai_tenants()
            return tenants[0] if tenants else None
        return None
    tenant = OwnerOpsService.get_tenant(int(tid))
    if not tenant or not getattr(tenant, "is_active", False):
        abort(404)
    return tenant


def _allowed_file(filename: str) -> bool:
    """Check if file extension is allowed."""
    ext = os.path.splitext(filename.lower())[1]
    return ext in ALLOWED_EXTENSIONS


@owner_bp.route("/ai-training/upload", methods=["GET", "POST"])
@owner_required
def ai_training_upload():
    """Upload training data from JSON or Excel files."""
    tenant = _resolve_training_tenant()
    tenants = OwnerOpsService.active_ai_tenants()

    if request.method == "GET":
        batches = []
        if tenant is not None:
            from services.ai_training_service import list_batches

            batches = list_batches(tenant.id)
        return render_template(
            "owner/ai_training_upload.html",
            tenant=tenant,
            tenants=tenants,
            batches=batches,
        )

    # POST - Handle file upload
    if "file" not in request.files:
        flash(gettext("لم يتم اختيار ملف."), "danger")
        return redirect(request.url)

    file = request.files["file"]
    if file.filename == "":
        flash(gettext("لم يتم اختيار ملف."), "danger")
        return redirect(request.url)

    if not _allowed_file(file.filename):
        flash(gettext("نوع الملف غير مدعوم. مسموح: JSON, XLSX, XLS"), "danger")
        return redirect(request.url)

    if not tenant:
        flash(gettext("يرجى اختيار مستأجر أولاً."), "danger")
        return redirect(request.url)

    try:
        # save_uploaded_file sanitises the name, enforces the extension
        # allowlist and size cap and checks the bytes against the declared
        # type. It returns a path relative to the configured upload root.
        relative_path = save_uploaded_file(file, UPLOAD_FOLDER, ALLOWED_EXTENSIONS)
        if not relative_path:
            flash(gettext("لم يتم اختيار ملف."), "danger")
            return redirect(request.url)
        upload_root = str(current_app.config.get("UPLOAD_ROOT") or current_app.static_folder)
        filepath = os.path.join(upload_root, relative_path)

        try:
            # Process based on file type (flush-only service; commit via atomic_transaction)
            ext = os.path.splitext(relative_path.lower())[1]
            with atomic_transaction("ai_training_upload"):
                if ext == ".json":
                    result = training_importer.import_from_json(filepath, tenant.id, current_user.id)
                else:  # .xlsx or .xls
                    result = training_importer.import_from_excel(filepath, tenant.id, current_user.id)
        finally:
            # Training data is tenant data. The saved copy has served its
            # purpose after the import; never leave it in the upload tree.
            try:
                os.remove(filepath)
            except OSError:
                logger.warning("Could not remove training upload %s", filepath, exc_info=True)

        if result["success"]:
            flash(
                gettext(
                    "تم استيراد %(count)d سجل تدريبي بنجاح من %(total)d سجل.",
                    count=result["processed"],
                    total=result["total"],
                ),
                "success",
            )
        else:
            flash(gettext("فشل الاستيراد: %(error)s", error=result.get("error", "Unknown error")), "danger")

        return redirect(url_for("owner.ai_training_upload", tenant_id=tenant.id))

    except Exception:
        logger.exception("Training file upload failed")
        flash(gettext("حدث خطأ أثناء معالجة الملف."), "danger")
        return redirect(request.url)


@owner_bp.route("/ai-training/progress")
@owner_required
def ai_training_progress():
    """Training progress dashboard with KPIs and charts."""
    tenant = _resolve_training_tenant()
    tenants = OwnerOpsService.active_ai_tenants()

    progress_data = {}
    metrics_data = {}
    health_report = {}
    velocity_data = {}

    if tenant:
        domain = request.args.get("domain", "")
        progress_data = get_training_progress(tenant.id, domain)
        metrics_data = get_training_metrics(tenant.id)
        health_report = get_training_health_report(tenant.id)
        velocity_data = get_learning_velocity(tenant.id)

    return render_template(
        "owner/ai_training_progress.html",
        tenant=tenant,
        tenants=tenants,
        progress_data=progress_data,
        metrics_data=metrics_data,
        health_report=health_report,
        velocity_data=velocity_data,
        selected_domain=request.args.get("domain", ""),
    )


@owner_bp.route("/ai-training/metrics")
@owner_required
def ai_training_metrics():
    """Detailed training metrics API."""
    tenant = _resolve_training_tenant()
    if not tenant:
        abort(404)

    metrics = get_training_metrics(tenant.id)
    return jsonify(metrics)


@owner_bp.route("/ai-training/concept/<concept_name>")
@owner_required
def ai_training_concept(concept_name):
    """Detailed concept information."""
    tenant = _resolve_training_tenant()
    if not tenant:
        abort(404)

    details = get_concept_details(tenant.id, concept_name)
    return jsonify(details)


@owner_bp.route("/ai-training/knowledge-graph")
@owner_required
def ai_training_knowledge_graph():
    """Knowledge graph relationships - a real page, JSON on request."""
    tenant = _resolve_training_tenant()
    if not tenant:
        abort(404)

    concept = request.args.get("concept", "")
    relationships = get_knowledge_graph_relationships(tenant.id, concept)
    if request.args.get("format") == "json":
        return jsonify({"relationships": relationships})
    return render_template(
        "owner/ai_training_knowledge_graph.html",
        tenant=tenant,
        relationships=relationships,
        concept=concept,
    )


@owner_bp.route("/ai-training/health")
@owner_required
def ai_training_health():
    """Training health report - a real page, JSON on request."""
    tenant = _resolve_training_tenant()
    if not tenant:
        abort(404)

    health = get_training_health_report(tenant.id)
    if request.args.get("format") == "json":
        return jsonify(health)
    return render_template("owner/ai_training_health.html", tenant=tenant, health=health)


@owner_bp.route("/ai-training/batches")
@owner_required
def ai_training_batches():
    """List training batches."""
    tenant = _resolve_training_tenant()
    if not tenant:
        abort(404)

    from models.ai_training_advanced import AiTrainingBatch
    from utils.tenanting import without_tenant_scope

    # The resolved tenant may differ from the session tenant (platform owner
    # has none), so query without the auto-scope and filter explicitly.
    with without_tenant_scope():
        batches = (
            AiTrainingBatch.query.filter(AiTrainingBatch.tenant_id == tenant.id)
            .order_by(AiTrainingBatch.created_at.desc())
            .limit(50)
            .all()
        )

    return render_template(
        "owner/ai_training_batches.html",
        tenant=tenant,
        batches=[b.to_dict() for b in batches],
    )


@owner_bp.route("/ai-training/semantic-train", methods=["POST"])
@owner_required
def ai_semantic_train():
    """Train from semantic Q&A pair."""
    tenant = _resolve_training_tenant()
    if not tenant:
        abort(404)

    question = request.form.get("question", "").strip()
    answer = request.form.get("answer", "").strip()

    if not question or not answer:
        flash(gettext("السؤال والإجابة مطلوبان."), "danger")
        return redirect(url_for("owner.ai_training_progress", tenant_id=tenant.id))

    try:
        with atomic_transaction("semantic_train"):
            result = AdvancedTrainer().train_semantic_model(tenant.id, question, answer)
        flash(
            gettext(
                "تم التدريب الدلالي بنجاح: %(concepts)d مفاهيم مستخلصة.",
                concepts=result["concepts_extracted"],
            ),
            "success",
        )
    except Exception:
        logger.exception("Semantic training failed")
        flash(gettext("فشل التدريب الدلالي."), "danger")

    return redirect(url_for("owner.ai_training_progress", tenant_id=tenant.id))
