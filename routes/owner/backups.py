"""Backup management routes for the owner blueprint."""

import hashlib
import logging
import os
import time
import uuid

from flask_babel import gettext

from .common import (
    abort,
    current_user,
    error_response,
    flash,
    owner_bp,
    owner_required,
    redirect,
    render_template,
    request,
    safe_redirect_target,
    success_response,
    url_for,
)
from .shared import (
    _audit_owner_db_action,
    _backup_created_by_payload,
    _owner_backup_filename,
)

logger = logging.getLogger(__name__)

# A live restore is only allowed after a successful preview of the *same*
# archive, target, tenant and remap choice. Tokens are one-shot and short
# lived; they die with the process, which is safer than a persistent bypass.
_RESTORE_PREVIEWS: dict[str, dict] = {}
_PREVIEW_TTL_SECONDS = 30 * 60


def _restore_signature(user_id, filename: str, target_url: str, remap: bool, tenant_id) -> str:
    raw = f"{user_id}|{filename}|{target_url}|{int(bool(remap))}|{tenant_id or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _remember_preview(signature: str) -> str:
    now = time.time()
    for key, entry in list(_RESTORE_PREVIEWS.items()):
        if float(entry.get("expires", 0)) < now:
            _RESTORE_PREVIEWS.pop(key, None)
    token = uuid.uuid4().hex
    _RESTORE_PREVIEWS[signature] = {"token": token, "expires": now + _PREVIEW_TTL_SECONDS}
    return token


def _consume_preview(signature: str, token: str) -> bool:
    entry = _RESTORE_PREVIEWS.get(signature)
    if not entry or float(entry.get("expires", 0)) < time.time():
        _RESTORE_PREVIEWS.pop(signature, None)
        return False
    if (
        not token
        or hashlib.sha256(str(token).encode("utf-8")).digest()
        != hashlib.sha256(str(entry.get("token")).encode("utf-8")).digest()
    ):
        return False
    _RESTORE_PREVIEWS.pop(signature, None)
    return True


def _safe_uploads_destination(raw: str) -> str | None:
    """Only allow an uploads destination inside the repo's own directories."""
    value = (raw or "").strip()
    if not value:
        return None
    from services.backup_service import BackupService

    candidate = os.path.abspath(value)
    roots = [
        os.path.abspath(BackupService._BASEDIR),
        os.path.abspath("static"),
        os.path.abspath("instance"),
    ]
    if any(candidate == root or candidate.startswith(root + os.sep) for root in roots):
        return candidate
    return None


@owner_bp.route("/backup-now", methods=["POST"])
@owner_required
def backup_now():
    """نسخة نظام كاملة — platform owner/developer فقط."""
    from services.backup_service import BackupService

    payload = request.get_json(silent=True) if request.is_json else None
    description = (
        (payload or {}).get("description")
        or request.form.get("description")
        or f"System backup by {getattr(current_user, 'username', 'user')}"
    )

    backup = BackupService.create_backup(
        manual=True,
        description=description,
        scope="system",
        created_by=_backup_created_by_payload(),
    )
    if backup:
        _audit_owner_db_action(
            "create_backup",
            {
                "filename": backup.get("filename"),
                "size_mb": backup.get("size_mb"),
                "backup_scope": "system",
            },
        )

    if request.is_json:
        if backup:
            return success_response(
                data={
                    "filename": backup.get("filename"),
                    "size_mb": backup.get("size_mb"),
                }
            )
        return error_response(message=gettext("فشل إنشاء النسخة الاحتياطية"), status_code=400)
    else:
        if backup:
            flash(
                gettext(f"✅ تم إنشاء نسخة احتياطية: {backup['filename']} ({backup['size_mb']} MB)"),
                "success",
            )
        else:
            flash(gettext("❌ فشل إنشاء النسخة الاحتياطية"), "danger")
        return redirect(safe_redirect_target(request.referrer, "owner.dashboard"))


@owner_bp.route("/backups/create", methods=["POST"])
@owner_required
def create_scoped_backup():
    """إنشاء نسخة حسب النطاق: system | tenant | branch | store."""
    from services.backup_service import BackupService
    from utils.auth_helpers import is_global_owner_user
    from utils.tenanting import get_active_tenant_id

    scope = (request.form.get("scope") or "system").strip().lower()
    tenant_id = request.form.get("tenant_id", type=int)
    branch_id = request.form.get("branch_id", type=int)
    store_id = request.form.get("store_id", type=int)
    description = request.form.get("description") or ""

    if scope == "system":
        if not is_global_owner_user(current_user):
            _audit_owner_db_action("create_backup_denied", {"scope": scope, "reason": "not_global_owner"})
            abort(403)
    elif scope in ("tenant", "branch", "store"):
        if is_global_owner_user(current_user):
            if not tenant_id:
                flash(gettext("اختر الشركة (tenant) للنسخة"), "warning")
                return redirect(url_for("owner.list_backups"))
        else:
            active_tid = get_active_tenant_id(current_user)
            if not active_tid:
                abort(403)
            if tenant_id and int(tenant_id) != int(active_tid):
                _audit_owner_db_action(
                    "create_backup_denied",
                    {
                        "scope": scope,
                        "requested_tenant_id": tenant_id,
                        "active_tenant_id": active_tid,
                    },
                )
                abort(403)
            tenant_id = active_tid
        if scope == "branch":
            if not branch_id:
                flash(gettext("اختر الفرع"), "warning")
                return redirect(url_for("owner.list_backups"))
            if not is_global_owner_user(current_user):
                if getattr(current_user, "branch_id", None) != branch_id:
                    _audit_owner_db_action(
                        "create_backup_denied",
                        {"scope": scope, "branch_id": branch_id},
                    )
                    abort(403)
        if scope == "store" and not store_id:
            flash(gettext("اختر المتجر"), "warning")
            return redirect(url_for("owner.list_backups"))
    else:
        flash(gettext("نطاق النسخ غير مدعوم"), "warning")
        return redirect(url_for("owner.list_backups"))

    backup = BackupService.create_backup(
        manual=True,
        description=description or f"{scope} backup",
        scope=scope,
        tenant_id=tenant_id,
        branch_id=branch_id,
        store_id=store_id,
        created_by=_backup_created_by_payload(),
    )
    if backup:
        _audit_owner_db_action(
            "create_backup",
            {
                "filename": backup.get("filename"),
                "backup_scope": scope,
                "tenant_id": tenant_id,
            },
        )
        flash(gettext(f"تم إنشاء النسخة: {backup['filename']}"), "success")
    else:
        flash(gettext("فشل إنشاء النسخة الاحتياطية"), "danger")
    return redirect(url_for("owner.list_backups"))


@owner_bp.route("/backups/list")
@owner_required
def list_backups():
    """قائمة النسخ الاحتياطية (مفلترة حسب الصلاحية)."""
    from services.backup_service import BackupService

    ctx = BackupService.get_list_backups_context(current_user)

    return render_template(
        "owner/backups_list.html",
        backups=ctx["backups"],
        stats=ctx["stats"],
        schedule_settings=ctx["schedule_settings"],
        schedule_state=ctx["schedule_state"],
        backup_dir=ctx["backup_dir"],
        pg_tools=ctx["pg_tools"],
        tenants=ctx["tenants"],
        branches=ctx["branches"],
        stores=ctx["stores"],
        is_platform_owner=ctx["is_platform_owner"],
        now=ctx["now"],
    )


@owner_bp.route("/backups/info/<filename>")
@owner_required
def backup_info(filename):
    from services.backup_service import BackupService

    safe = _owner_backup_filename(filename)
    if not safe or not BackupService.user_may_access_backup(current_user, safe):
        return error_response(message="Invalid filename", status_code=400)
    info = BackupService.get_backup_info(safe)
    if not info:
        return error_response(message="Backup not found", status_code=404)
    return success_response(data={"info": info})


@owner_bp.route("/backups/verify/<filename>", methods=["POST"])
@owner_required
def verify_backup(filename):
    """التحقق من سلامة نسخة احتياطية"""
    from services.backup_service import BackupService

    safe = _owner_backup_filename(filename)
    if not safe or not BackupService.user_may_access_backup(current_user, safe):
        return error_response(message="Invalid filename", status_code=403)

    result = BackupService.verify_backup(safe)
    if result.get("valid"):
        _audit_owner_db_action("verify_backup", {"filename": safe, "format": result.get("format")})
        return success_response(data={"verified": True, "result": result})
    return success_response(data={"verified": False, "result": result})


@owner_bp.route("/backups/prepare-restore/<filename>", methods=["GET", "POST"])
@owner_required
def prepare_restore_backup(filename):
    """عرض أوامر الاستعادة الآمنة — لا يكتب على DB الحالية."""
    from services.backup_service import BackupService

    safe = _owner_backup_filename(filename)
    if not safe or not BackupService.user_may_access_backup(current_user, safe):
        flash(gettext("❌ غير مصرح بالوصول لهذه النسخة"), "danger")
        return redirect(url_for("owner.list_backups"))

    target_hint = (request.form.get("target_database_url") or "").strip()
    target_tenant_id = request.form.get("target_tenant_id", type=int)
    remap = request.form.get("remap") == "1"
    payload = BackupService.prepare_restore(
        safe,
        target_database_url=target_hint or None,
        target_tenant_id=target_tenant_id,
        remap=remap,
    )
    if request.method == "POST" or request.args.get("format") == "json":
        return success_response(data=payload)
    if not payload.get("ok"):
        flash(payload.get("error", gettext("فشل تجهيز الأوامر")), "danger")
        return redirect(url_for("owner.list_backups"))
    return render_template(
        "owner/backup_restore_instructions.html",
        filename=safe,
        commands=payload.get("commands", []),
        warning=payload.get("warning"),
        info=BackupService.get_backup_info(safe),
        confirmation_required=payload.get("confirmation_required") or "RESTORE CONFIRM",
        backup_scope=(payload.get("mode") or "").replace("_restore_to_new_db", "") or "system",
        remap=bool(payload.get("remap")),
    )


@owner_bp.route("/backups/restore-target/<filename>", methods=["POST"])
@owner_required
def restore_backup_target(filename):
    """استعادة system backup إلى قاعدة بيانات جديدة فقط."""
    from services.backup_service import BackupService
    from utils.auth_helpers import is_global_owner_user

    safe = _owner_backup_filename(filename)
    if not safe or not is_global_owner_user(current_user):
        flash(gettext("❌ غير مصرح"), "danger")
        return redirect(url_for("owner.list_backups"))

    info = BackupService.get_backup_info(safe) or {}
    manifest = info.get("manifest") or {}
    scope = manifest.get("backup_scope") or "system"
    target_url = (request.form.get("target_database_url") or "").strip()
    if not target_url:
        target_url = (os.environ.get("TARGET_TEST_DATABASE_URL") or "").strip()
    if not target_url:
        flash(gettext("❌ حدد TARGET_DATABASE_URL لقاعدة اختبار جديدة"), "danger")
        return redirect(url_for("owner.list_backups"))

    confirmation = (request.form.get("restore_confirm") or "").strip()
    remap = request.form.get("remap") == "1"
    target_tenant_id = request.form.get("target_tenant_id", type=int)
    dry_run = request.form.get("dry_run") == "1"
    restore_uploads = request.form.get("restore_uploads") == "1"
    uploads_destination = (
        _safe_uploads_destination(request.form.get("uploads_destination") or "") if restore_uploads else None
    )
    if restore_uploads and request.form.get("uploads_destination") and not uploads_destination:
        _audit_owner_db_action("restore_uploads_path_denied", {"filename": safe})
        flash(gettext("❌ مسار رفع الملفات خارج المسموح."), "danger")
        return redirect(url_for("owner.list_backups"))

    # Scoped remaps use a different typed string from a plain restore. This is
    # also what the prepare-restore page tells the operator to type.
    scoped = scope in ("tenant", "branch", "store")
    expected_confirm = "REMAP CONFIRM" if (scoped and remap) else "RESTORE CONFIRM"
    if confirmation != expected_confirm:
        _audit_owner_db_action(
            "restore_confirmation_denied",
            {"filename": safe, "expected": expected_confirm, "scope": scope},
        )
        flash(gettext(f"❌ يلزم تأكيد نصي: {expected_confirm}"), "danger")
        return redirect(url_for("owner.list_backups"))

    signature = _restore_signature(current_user.id, safe, target_url, remap, target_tenant_id)
    if not dry_run:
        token = (request.form.get("preview_token") or "").strip()
        if not _consume_preview(signature, token):
            _audit_owner_db_action("restore_preview_required", {"filename": safe, "scope": scope})
            flash(gettext("❌ يجب تشغيل معاينة جافة ناجحة قبل الاستعادة الفعلية."), "danger")
            return redirect(url_for("owner.list_backups"))

    checksum = ""
    backup_path = os.path.join(BackupService.BACKUP_DIR, safe)
    if os.path.isfile(backup_path):
        try:
            checksum = BackupService._sha256_file(backup_path)
        except Exception:
            logger.warning("Could not checksum backup %s", safe, exc_info=True)

    audit_payload = {
        "filename": safe,
        "scope": scope,
        "remap": remap,
        "dry_run": dry_run,
        "checksum": checksum,
        "uploads_destination": uploads_destination or "",
        "target_tenant_id": target_tenant_id,
    }
    if scoped:
        result = BackupService.restore_scoped_backup_to_target_db(
            safe,
            target_url,
            confirmation=confirmation,
            remap=remap,
            target_tenant_id=target_tenant_id,
            restore_uploads=restore_uploads,
            uploads_dest_root=uploads_destination,
            dry_run=dry_run,
        )
    else:
        result = BackupService.restore_backup_to_target_db(
            safe,
            target_url,
            confirmation=confirmation,
            restore_uploads=restore_uploads,
        )
    audit_payload["target_db"] = result.get("target_db")
    audit_payload["masked_host"] = result.get("masked_host")

    if result.get("ok"):
        if dry_run:
            preview_token = _remember_preview(signature)
            audit_payload["preview_token"] = preview_token
            _audit_owner_db_action("restore_backup_dry_run", audit_payload)
            if request.is_json or "application/json" in request.headers.get("Accept", ""):
                return success_response(data={**result, "preview_token": preview_token})
            flash(
                gettext("✅ نجحت المعاينة الجافة. رمز المتابعة: ") + preview_token,
                "success",
            )
        else:
            _audit_owner_db_action("restore_backup_target", audit_payload)
            flash(gettext("✅ تمت الاستعادة إلى قاعدة الهدف"), "success")
    else:
        audit_payload["errors"] = result.get("errors") or []
        _audit_owner_db_action("restore_backup_failed", audit_payload)
        err = "; ".join(result.get("errors") or ["restore failed"])
        flash(gettext(f"❌ فشلت الاستعادة: {err[:300]}"), "danger")
    return redirect(url_for("owner.list_backups"))


@owner_bp.route("/backups/delete", methods=["POST"])
@owner_required
def delete_backup():
    """حذف نسخة احتياطية - يدوية فقط"""
    from services.backup_service import BackupService

    filename = request.form.get("filename")
    safe = _owner_backup_filename(filename or "")
    if not safe or not BackupService.user_may_access_backup(current_user, safe):
        flash(gettext("❌ اسم الملف مطلوب أو غير صالح!"), "danger")
        return redirect(url_for("owner.list_backups"))

    backups = BackupService.list_backups_for_user(current_user)
    record = next((b for b in backups if b["filename"] == safe), None)
    if not record:
        flash(gettext("❌ النسخة الاحتياطية غير موجودة!"), "danger")
        return redirect(url_for("owner.list_backups"))

    # Deletion is manual-only, typed, and audited. Retention is the only path
    # that may remove automatic backups.
    typed = (request.form.get("confirm_delete") or "").strip()
    if typed != "DELETE BACKUP":
        _audit_owner_db_action("delete_backup_confirmation_denied", {"filename": safe})
        flash(gettext("❌ يلزم كتابة DELETE BACKUP للتأكيد."), "danger")
        return redirect(url_for("owner.list_backups"))
    if not record.get("manual"):
        _audit_owner_db_action("delete_backup_auto_denied", {"filename": safe})
        flash(gettext("❌ لا يمكن حذف نسخة تلقوية يدوياً — النسخ التلقائية تُحذف بالاحتفاظ فقط."), "danger")
        return redirect(url_for("owner.list_backups"))
    if BackupService.backup_is_protected(safe):
        _audit_owner_db_action("delete_backup_protected_denied", {"filename": safe})
        flash(gettext("❌ هذه النسخة محمية علامة الاحتفاظ (keep)."), "danger")
        return redirect(url_for("owner.list_backups"))

    checksum = ""
    backup_path = os.path.join(BackupService.BACKUP_DIR, safe)
    if os.path.isfile(backup_path):
        try:
            checksum = BackupService._sha256_file(backup_path)
        except Exception:
            logger.warning("Could not checksum backup before delete %s", safe, exc_info=True)

    success = BackupService.delete_backup(safe)
    _audit_owner_db_action(
        "delete_backup" if success else "delete_backup_failed",
        {"filename": safe, "checksum": checksum, "manual": bool(record.get("manual"))},
    )

    if success:
        flash(gettext(f"✅ تم حذف النسخة الاحتياطية: {safe}"), "success")
    else:
        flash(gettext("❌ فشل حذف النسخة الاحتياطية!"), "danger")

    return redirect(url_for("owner.list_backups"))


@owner_bp.route("/backups/download/<filename>")
@owner_required
def download_backup(filename):
    """تحميل نسخة احتياطية"""
    import os

    from flask import send_file

    from services.backup_service import BackupService

    safe = _owner_backup_filename(filename)
    if not safe or not BackupService.user_may_access_backup(current_user, safe):
        _audit_owner_db_action("download_backup_denied", {"filename": filename})
        flash(gettext("❌ غير مصرح"), "danger")
        return redirect(url_for("owner.list_backups"))
    backup_path: str = os.path.join(BackupService.BACKUP_DIR, safe)

    if not os.path.exists(backup_path):
        flash(gettext("❌ النسخة الاحتياطية غير موجودة!"), "danger")
        return redirect(url_for("owner.list_backups"))

    try:
        mimetype = "application/gzip" if safe.endswith(".gz") else "application/octet-stream"
        _audit_owner_db_action("download_backup", {"filename": safe})
        return send_file(backup_path, as_attachment=True, download_name=safe, mimetype=mimetype)
    except Exception:
        flash(gettext("❌ فشل التحميل: خطأ داخلي"), "danger")
        return redirect(url_for("owner.list_backups"))


@owner_bp.route("/backups/upload", methods=["POST"])
@owner_required
def upload_backup():
    """Accept a backup archive from the operator's disk for restore review."""
    from datetime import UTC, datetime

    from werkzeug.utils import secure_filename

    from services.backup_service import BackupService
    from utils.auth_helpers import is_global_owner_user

    if not is_global_owner_user(current_user):
        flash(gettext("❌ غير مصرح"), "danger")
        return redirect(url_for("owner.list_backups"))
    # The request cap is raised for production (MAX_CONTENT_LENGTH_MB) so a
    # backup archive can be uploaded; this route is owner-only and streams the
    # file to disk.
    uploaded = request.files.get("backup_file")
    if uploaded is None or not uploaded.filename:
        flash(gettext("❌ اختر ملف نسخة احتياطية."), "danger")
        return redirect(url_for("owner.list_backups"))
    safe = BackupService.sanitize_filename(secure_filename(uploaded.filename))
    if not safe or not safe.endswith(".tar.gz"):
        flash(gettext("❌ اسم أو صيغة الملف غير مدعومة (azad_backup_*.tar.gz)."), "danger")
        return redirect(url_for("owner.list_backups"))
    os.makedirs(BackupService.BACKUP_DIR, exist_ok=True)
    if os.path.exists(os.path.join(BackupService.BACKUP_DIR, safe)):
        # Keep the strict azad_backup_<scope>_<date>_<time>_<hex>.tar.gz shape
        # the access checks parse; only the timestamp and hex change.
        import re

        match = re.match(
            r"^(azad_backup_[a-z0-9_-]+?)_\d{8}_\d{6}_[0-9a-f]+(\.tar\.gz)$",
            safe,
            re.IGNORECASE,
        )
        if not match:
            flash(gettext("❌ يوجد ملف بنفس الاسم ولا يمكن اشتقاق اسم صالح بديل."), "danger")
            return redirect(url_for("owner.list_backups"))
        safe = f"{match.group(1)}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{match.group(2)}"
    dest = os.path.join(BackupService.BACKUP_DIR, safe)
    uploaded.save(dest)
    _audit_owner_db_action("upload_backup", {"filename": safe, "size": os.path.getsize(dest)})
    flash(gettext(f"✅ تم رفع النسخة الاحتياطية: {safe}"), "success")
    return redirect(url_for("owner.prepare_restore_backup", filename=safe))


@owner_bp.route("/scheduled-backups", methods=["GET", "POST"])
@owner_required
def scheduled_backups():
    """النسخ الاحتياطي المجدول"""
    from services.backup_service import BackupService

    if request.method == "POST":
        settings = {
            "enabled": request.form.get("enabled") == "on",
            "frequency": request.form.get("frequency", "daily"),
            "backup_time": request.form.get("backup_time", "02:00"),
            "keep_count": request.form.get("keep_count", 5, type=int) or 5,
        }
        BackupService.save_schedule_settings(settings)

        flash(gettext("✅ تم حفظ إعدادات النسخ الاحتياطي"), "success")
        return redirect(url_for("owner.scheduled_backups"))

    settings = BackupService.get_schedule_settings()
    schedule_state = BackupService.get_schedule_state()

    backups = BackupService.list_backups(auto_only=True)
    stats = BackupService.get_backup_stats()

    return render_template(
        "owner/scheduled_backups.html",
        settings=settings,
        schedule_state=schedule_state,
        backups=backups,
        stats=stats,
    )
