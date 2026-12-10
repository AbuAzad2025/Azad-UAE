"""User management and roles/permissions routes for the owner blueprint."""

import logging
import re

from flask_babel import gettext

from models.enums import RETIRED_PERMISSION_CODES, RoleEnum
from services.logging_core import LoggingCore
from utils.db_safety import atomic_transaction
from utils.error_messages import safe_error

from .common import (
    User,
    current_user,
    db,
    flash,
    get_active_tenant_id,
    limiter,
    owner_bp,
    owner_required,
    redirect,
    render_template,
    request,
    role_level_for,
    role_level_for_user,
    url_for,
)
from .shared import _invalidate_owner_changes

logger = logging.getLogger(__name__)

# The JS form must derive its "global role" behaviour from this server-side
# list. A hardcoded list in the template drifts the moment a role is added.
GLOBAL_ROLE_SLUGS = tuple(sorted(RoleEnum.global_scope_values()))
# Deactivating or deleting these roles would lock the platform out of its own
# owner panel. They are protected; their permission sets are still editable.
PROTECTED_ROLE_SLUGS = frozenset({RoleEnum.OWNER.value, RoleEnum.DEVELOPER.value, RoleEnum.SUPER_ADMIN.value})
_ROLE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{2,49}$")


def _create_form_context(roles, branches, tenants, form_data, *, show_picker=True):
    return render_template(
        "owner/create_user.html",
        roles=roles,
        branches=branches,
        tenants=tenants,
        show_tenant_picker=show_picker,
        form_data=form_data,
        global_role_slugs=GLOBAL_ROLE_SLUGS,
    )


def _edit_form_context(user, roles, branches, tenants):
    return render_template(
        "owner/edit_user.html",
        user=user,
        roles=roles,
        branches=branches,
        tenants=tenants,
        global_role_slugs=GLOBAL_ROLE_SLUGS,
    )


def _user_snapshot(user):
    """Non-sensitive before/after snapshot for the user audit trail."""
    if user is None:
        return None
    return {
        "id": getattr(user, "id", None),
        "username": getattr(user, "username", None),
        "email": getattr(user, "email", None),
        "full_name": getattr(user, "full_name", None),
        "role_id": getattr(user, "role_id", None),
        "branch_id": getattr(user, "branch_id", None),
        "tenant_id": getattr(user, "tenant_id", None),
        "is_owner": getattr(user, "is_owner", None),
        "is_active": getattr(user, "is_active", None),
    }


def _audit_user(action, user, before, after):
    LoggingCore.log_audit(
        action,
        "users",
        getattr(user, "id", None),
        {"before": before, "after": after or _user_snapshot(user)},
    )


def _effective_tenant_id(form_tenant_id, *, is_owner, role, actor):
    """Resolve the target tenant, clearing it on a platform promotion.

    An owner/developer is platform authority only while tenant_id is NULL.
    Keeping a stale tenant on a promoted account created the exact authority
    confusion that let a tenant-scoped developer reach owner surfaces.
    """
    from utils.auth_helpers import is_global_owner_user

    slug = getattr(role, "slug", None) if role else None
    promoted = bool(is_owner) or slug in RoleEnum.global_scope_values()
    if promoted:
        return None
    if is_global_owner_user(actor):
        return form_tenant_id or get_active_tenant_id(actor)
    return get_active_tenant_id(actor)


def _validated_branch_id(branch_id, tenant_id):
    """Ensure a submitted branch belongs to the TARGET tenant.

    The edit form used to render branches of the actor's active tenant while
    accepting a branch from the target tenant, which let a cross-tenant branch
    be attached to a user. A tenantless platform user may not carry a branch.
    """
    if branch_id in (None, "", 0, "0"):
        return None
    from models import Branch
    from utils.tenanting import without_tenant_scope

    with without_tenant_scope():
        branch = db.session.get(Branch, int(branch_id))
    if branch is None or getattr(branch, "is_active", True) is not True:
        raise ValueError(gettext("الفرع المحدد غير موجود أو غير نشط."))
    if tenant_id is None:
        # Platform owner/developer accounts are not tied to a branch.
        return None
    if int(getattr(branch, "tenant_id", -1) or -1) != int(tenant_id):
        raise ValueError(gettext("الفرع المحدد لا ينتمي إلى الشركة المستهدفة."))
    return int(branch_id)


@owner_bp.route("/users-list")
@owner_required
def users_list():
    """قائمة المستخدمين — platform: all or filtered by active tenant."""
    from services.user_service import UserService
    from utils.tenanting import get_active_tenant_id

    tid = get_active_tenant_id(current_user)
    context = UserService.get_users_list_context(tenant_id=tid)
    return render_template(
        "owner/users_list.html",
        users=context["users"],
        stats=context["stats"],
        active_tenant_id=context["active_tenant_id"],
        tenants=context["tenants"],
    )


@owner_bp.route("/users/create", methods=["GET", "POST"])
@owner_required
@limiter.limit("5 per minute", methods=["POST"])
def create_user():
    """إضافة مستخدم جديد"""
    from services.user_service import UserService
    from utils.password_validator import PasswordValidator
    from utils.tenanting import get_active_tenant_id

    current_level = role_level_for_user(current_user)
    roles = UserService.creatable_roles(current_level)
    tid = get_active_tenant_id(current_user)
    tenants = UserService.active_tenants()
    preselect_tenant_id = request.args.get("tenant_id", type=int)
    form_tenant_id = request.form.get("tenant_id", type=int)
    user_tenant_id = form_tenant_id or preselect_tenant_id or tid
    branches = UserService.tenant_branches(user_tenant_id)
    default_form = {"is_active": "on"}

    if request.method == "POST":

        def _form_values():
            values = request.form.to_dict()
            values["is_owner"] = "on" if request.form.get("is_owner") == "on" else "off"
            values["is_active"] = "on" if request.form.get("is_active") == "on" else "off"
            return values

        def _fail(message, category="error"):
            flash(message, category)
            return _create_form_context(roles, branches, tenants, _form_values())

        try:
            from utils.field_validators import FieldValidationError, normalize_user_email_required
            from utils.sanitizer import InputSanitizer

            username = str(InputSanitizer.sanitize_text(request.form.get("username", ""), max_length=50)).strip()
            try:
                email = normalize_user_email_required(request.form.get("email"))
            except FieldValidationError as exc:
                return _fail(safe_error(exc, context=__name__))
            password = request.form.get("password", "").strip()
            full_name = InputSanitizer.sanitize_text(request.form.get("full_name", ""), max_length=100)
            role_id = request.form.get("role_id", type=int)
            requested_is_owner = request.form.get("is_owner") == "on"
            is_owner = requested_is_owner if current_user.is_owner else False
            is_active = request.form.get("is_active") == "on"
            raw_branch_id = request.form.get("branch_id", type=int) or None

            if not username or not password:
                from utils.error_messages import ErrorMessages

                return _fail(ErrorMessages.user_required_fields())

            if not role_id:
                return _fail(gettext("⚠️ يرجى اختيار الدور الوظيفي."), "warning")

            is_valid, errors = PasswordValidator.validate(password)
            if not is_valid:
                from utils.error_messages import ErrorMessages

                return _fail(ErrorMessages.weak_password(errors), "danger")

            role = UserService.get_role(role_id)
            if role is None:
                return _fail(gettext("⚠️ يرجى اختيار الدور الوظيفي."), "warning")

            # Resolve the target tenant and branch BEFORE rendering any form or
            # writing anything, so the picker and the submitted branch agree.
            user_tenant_id = _effective_tenant_id(form_tenant_id, is_owner=is_owner, role=role, actor=current_user)
            from utils.auth_helpers import user_may_have_null_tenant

            if user_tenant_id is None and not user_may_have_null_tenant(is_owner=is_owner, role=role):
                return _fail(gettext("⚠️ يرجى اختيار الشركة المستهدفة."), "warning")
            branches = UserService.tenant_branches(user_tenant_id)
            try:
                branch_id = _validated_branch_id(raw_branch_id, user_tenant_id)
            except ValueError as exc:
                return _fail(safe_error(exc, context=__name__), "danger")

            existing = UserService.find_username_conflict_in_tenant(username, user_tenant_id)
            if existing:
                from utils.error_messages import ErrorMessages

                return _fail(ErrorMessages.user_exists(username))

            from utils.branching import role_requires_branch

            if role_requires_branch(role, is_owner=is_owner) and not branch_id:
                return _fail(gettext("⚠️ يجب ربط هذا المستخدم بفرع محدد."), "warning")
            if role_level_for(getattr(role, "slug", None)) > current_level:
                return _fail(gettext("⚠️ لا يمكنك تعيين دور أعلى من دورك."), "danger")

            from utils.auth_helpers import enforce_company_user_tenant

            user = User(
                username=username,
                email=email,
                full_name=full_name,
                role_id=role_id,
                branch_id=branch_id,
                tenant_id=user_tenant_id,
                is_owner=is_owner,
                is_active=is_active,
            )
            user.set_password(password)
            enforce_company_user_tenant(user, role=role, is_owner=is_owner)

            with atomic_transaction("create_user"):
                db.session.add(user)
                db.session.flush()
            _audit_user("create", user, None, _user_snapshot(user))
            _invalidate_owner_changes()
            flash(gettext(f"تم إضافة المستخدم {username} بنجاح"), "success")
            return redirect(url_for("owner.users_list"))

        except Exception as e:
            from utils.error_messages import ErrorMessages

            flash(ErrorMessages.user_update_failed(safe_error(e, context=__name__)), "error")
            return _create_form_context(roles, branches, tenants, _form_values())

    if preselect_tenant_id:
        default_form["tenant_id"] = str(preselect_tenant_id)
    return _create_form_context(roles, branches, tenants, default_form)


@owner_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@owner_required
@limiter.limit("10 per minute", methods=["POST"])
def edit_user(user_id):
    """تعديل مستخدم"""
    from services.user_service import UserService

    user = UserService.get_user_or_404(user_id)
    current_level = role_level_for_user(current_user)
    # The owner panel must still be able to edit platform accounts, so the
    # owner/developer exclusions of the tenant surface do not apply here.
    roles = UserService.roles_visible_to_level(current_level, include_platform_roles=True)
    tenants = UserService.active_tenants()
    tid = get_active_tenant_id(current_user)
    form_tenant_id = request.form.get("tenant_id", type=int)
    target_tenant_id = form_tenant_id if form_tenant_id is not None else getattr(user, "tenant_id", None)
    if target_tenant_id is None:
        target_tenant_id = tid
    branches = UserService.tenant_branches(target_tenant_id)

    if request.method == "POST":
        try:
            before = _user_snapshot(user)
            role_id = request.form.get("role_id", type=int)
            requested_is_owner = request.form.get("is_owner") == "on"
            is_owner = requested_is_owner if current_user.is_owner else user.is_owner
            raw_branch_id = request.form.get("branch_id", type=int) or None
            role = UserService.get_role(role_id)
            from utils.branching import role_requires_branch

            if role is None:
                flash(gettext("⚠️ يرجى اختيار الدور الوظيفي."), "warning")
                return _edit_form_context(user, roles, branches, tenants)
            if role_requires_branch(role, is_owner=is_owner) and not raw_branch_id:
                flash(gettext("⚠️ يجب ربط هذا المستخدم بفرع محدد."), "warning")
                return _edit_form_context(user, roles, branches, tenants)
            if role_level_for(getattr(role, "slug", None)) > current_level:
                flash(gettext("⚠️ لا يمكنك تعيين دور أعلى من دورك."), "danger")
                return _edit_form_context(user, roles, branches, tenants)

            target_tenant_id = _effective_tenant_id(form_tenant_id, is_owner=is_owner, role=role, actor=current_user)
            from utils.auth_helpers import user_may_have_null_tenant

            if target_tenant_id is None and not user_may_have_null_tenant(is_owner=is_owner, role=role):
                flash(gettext("⚠️ يرجى اختيار الشركة المستهدفة."), "warning")
                return _edit_form_context(user, roles, branches, tenants)
            branches = UserService.tenant_branches(target_tenant_id)
            try:
                branch_id = _validated_branch_id(raw_branch_id, target_tenant_id)
            except ValueError as exc:
                flash(safe_error(exc, context=__name__), "danger")
                return _edit_form_context(user, roles, branches, tenants)

            # A tenant change invalidates the old branch. It is cleared unless
            # the form supplied a branch that belongs to the new tenant.
            tenant_changed = int(getattr(user, "tenant_id", -1) or -1) != int(target_tenant_id or -1)
            if tenant_changed and raw_branch_id is None:
                branch_id = None  # never carry the old tenant's branch across

            from utils.field_validators import FieldValidationError, normalize_user_email_required
            from utils.sanitizer import InputSanitizer

            username = str(InputSanitizer.sanitize_text(request.form.get("username", ""), max_length=50)).strip()
            try:
                email = normalize_user_email_required(request.form.get("email"))
            except FieldValidationError as exc:
                flash(safe_error(exc, context=__name__), "error")
                return _edit_form_context(user, roles, branches, tenants)

            new_password = request.form.get("new_password", "").strip()
            from utils.auth_helpers import enforce_company_user_tenant

            # Validate everything before touching the ORM object: a failed
            # validation must not leave a dirty user in the shared session.
            with atomic_transaction("edit_user"):
                user.username = username
                user.email = email
                user.full_name = request.form.get("full_name", "").strip()
                user.role_id = role_id
                user.branch_id = branch_id
                user.tenant_id = target_tenant_id
                user.is_owner = is_owner
                user.is_active = request.form.get("is_active") == "on"
                enforce_company_user_tenant(user, role=role, is_owner=is_owner)
                if new_password:
                    user.set_password(new_password)
                db.session.flush()
            _audit_user("update", user, before, _user_snapshot(user))
            _invalidate_owner_changes()
            flash(gettext(f"تم تحديث المستخدم {user.username} بنجاح"), "success")
            return redirect(url_for("owner.users_list"))

        except Exception as e:
            flash(gettext(f"خطأ في تحديث المستخدم: {safe_error(e, context=__name__)}"), "error")

    return _edit_form_context(user, roles, branches, tenants)


@owner_bp.route("/users/<int:user_id>/profile")
@owner_required
def user_profile(user_id):
    """الملف الشخصي للمستخدم — مع نشاطات AuditLog حقيقية."""
    from services.user_service import UserService

    user = UserService.get_user_or_404(user_id)
    tid = get_active_tenant_id(current_user)

    # Sale/Payment stats scoped by tenant for security
    context = UserService.user_profile_context(user_id, tid)

    return render_template(
        "owner/user_profile.html",
        user=user,
        stats=context["stats"],
        recent_sales=context["recent_sales"],
        recent_audits=context["recent_audits"],
    )


@owner_bp.route("/users/<int:user_id>/delete", methods=["POST"])
@owner_required
def delete_user(user_id):
    """حذف مستخدم"""
    from services.user_service import UserService

    user = UserService.get_user_or_404(user_id)

    from utils.error_messages import ErrorMessages

    if user.is_owner:
        flash(ErrorMessages.user_delete_owner(), "error")
        return redirect(url_for("owner.users_list"))

    if user.id == current_user.id:
        flash(ErrorMessages.user_delete_self(), "error")
        return redirect(url_for("owner.users_list"))

    try:
        before = _user_snapshot(user)
        with atomic_transaction("delete_user"):
            user.is_active = False
            db.session.flush()
        _audit_user("deactivate", user, before, _user_snapshot(user))
        _invalidate_owner_changes()
        flash(gettext(f"تم تعطيل المستخدم {user.username}"), "success")
    except Exception as e:
        flash(gettext(f"تعذر تعطيل المستخدم: {safe_error(e, context=__name__)}"), "error")

    return redirect(url_for("owner.users_list"))


# ── Owner-only role lifecycle ────────────────────────────────────────────────


def _role_form_context(**overrides):
    from services.role_service import RoleService

    tid = get_active_tenant_id(current_user)
    context = RoleService.get_roles_permissions_context(tenant_id=tid)
    values = {
        "roles": context["roles"],
        "permissions": context["permissions"],
        "perm_categories": context["perm_categories"],
        "role_user_counts": context["role_user_counts"],
        "global_role_slugs": GLOBAL_ROLE_SLUGS,
        "retired_permission_codes": frozenset(RETIRED_PERMISSION_CODES),
    }
    values.update(overrides)
    return render_template("owner/roles_permissions.html", **values)


def _validate_role_fields(name, slug, *, role_id=None):
    from sqlalchemy import or_

    from models import Role

    name = str(name or "").strip()
    slug = str(slug or "").strip().lower()
    if not name or len(name) > 50:
        raise ValueError(gettext("اسم الدور مطلوب ويجب ألا يتجاوز 50 حرفاً."))
    if not slug or len(slug) > 50 or not _ROLE_SLUG_RE.match(slug):
        raise ValueError(gettext("معرّف الدور يجب أن يكون 3-50 حرفاً صغيراً أو أرقاماً أو شرطة سفلية."))
    conflict = Role.query.filter(or_(Role.name == name, Role.slug == slug)).first()
    if conflict is not None and (role_id is None or int(conflict.id) != int(role_id)):
        raise ValueError(gettext("اسم الدور أو معرّفه مستخدم مسبقاً."))
    return name, slug


def _selected_permissions():
    from models import Permission

    ids = []
    for raw in request.form.getlist("permission_ids"):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not ids:
        return []
    return [
        p
        for p in Permission.query.filter(Permission.id.in_(ids)).all()
        if getattr(p, "code", None) not in RETIRED_PERMISSION_CODES
    ]


def _role_snapshot(role):
    if role is None:
        return None
    return {
        "id": getattr(role, "id", None),
        "name": getattr(role, "name", None),
        "name_ar": getattr(role, "name_ar", None),
        "slug": getattr(role, "slug", None),
        "description": getattr(role, "description", None),
        "is_active": getattr(role, "is_active", None),
        "permissions": sorted(getattr(p, "code", "") for p in (getattr(role, "permissions", None) or [])),
    }


def _audit_role(action, role, before):
    LoggingCore.log_audit(
        action,
        "roles",
        getattr(role, "id", None),
        {"before": before, "after": _role_snapshot(role)},
    )


@owner_bp.route("/roles/create", methods=["POST"])
@owner_required
@limiter.limit("10 per minute", methods=["POST"])
def create_role():
    from models import Role

    try:
        name, slug = _validate_role_fields(request.form.get("name"), request.form.get("slug"))
        permissions = _selected_permissions()
        role = Role(
            name=name,
            name_ar=request.form.get("name_ar") or None,
            slug=slug,
            description=request.form.get("description") or None,
            is_active=True,
            permissions=permissions,
        )
        with atomic_transaction("create_role"):
            db.session.add(role)
            db.session.flush()
        _audit_role("create", role, None)
        flash(gettext(f"تم إنشاء الدور {name} بنجاح"), "success")
    except Exception as exc:
        flash(gettext(f"خطأ في إنشاء الدور: {safe_error(exc, context=__name__)}"), "error")
    return redirect(url_for("owner.roles_permissions"))


@owner_bp.route("/roles/<int:role_id>/edit", methods=["POST"])
@owner_required
@limiter.limit("10 per minute", methods=["POST"])
def edit_role(role_id):
    from models import Role

    role = db.session.get(Role, role_id)
    if role is None:
        flash(gettext("الدور غير موجود."), "error")
        return redirect(url_for("owner.roles_permissions"))
    try:
        before = _role_snapshot(role)
        name, slug = _validate_role_fields(request.form.get("name"), request.form.get("slug"), role_id=role_id)
        if getattr(role, "slug", None) in PROTECTED_ROLE_SLUGS and slug != role.slug:
            raise ValueError(gettext("لا يمكن تغيير معرّف دور أساسي في المنصة."))
        permissions = _selected_permissions()
        with atomic_transaction("edit_role"):
            role.name = name
            role.name_ar = request.form.get("name_ar") or None
            role.slug = slug
            role.description = request.form.get("description") or None
            role.permissions = permissions
            db.session.flush()
        _audit_role("update", role, before)
        flash(gettext("تم تحديث الدور بنجاح"), "success")
    except Exception as exc:
        flash(gettext(f"خطأ في تحديث الدور: {safe_error(exc, context=__name__)}"), "error")
    return redirect(url_for("owner.roles_permissions"))


@owner_bp.route("/roles/<int:role_id>/toggle-active", methods=["POST"])
@owner_required
def toggle_role_active(role_id):
    from models import Role

    role = db.session.get(Role, role_id)
    if role is None:
        flash(gettext("الدور غير موجود."), "error")
        return redirect(url_for("owner.roles_permissions"))
    if getattr(role, "slug", None) in PROTECTED_ROLE_SLUGS:
        flash(gettext("لا يمكن إيقاف دور أساسي في المنصة."), "error")
        return redirect(url_for("owner.roles_permissions"))
    try:
        before = _role_snapshot(role)
        with atomic_transaction("toggle_role_active"):
            role.is_active = not bool(getattr(role, "is_active", True))
            db.session.flush()
        _audit_role("toggle_active", role, before)
        state = gettext("تفعيل") if role.is_active else gettext("إلغاء تفعيل")
        flash(gettext(f"تم {state} الدور {role.name}"), "success")
    except Exception as exc:
        flash(gettext(f"خطأ في تغيير حالة الدور: {safe_error(exc, context=__name__)}"), "error")
    return redirect(url_for("owner.roles_permissions"))


@owner_bp.route("/roles/<int:role_id>/delete", methods=["POST"])
@owner_required
def delete_role(role_id):
    from models import Role

    role = db.session.get(Role, role_id)
    if role is None:
        flash(gettext("الدور غير موجود."), "error")
        return redirect(url_for("owner.roles_permissions"))
    if getattr(role, "slug", None) in PROTECTED_ROLE_SLUGS:
        flash(gettext("لا يمكن حذف دور أساسي في المنصة."), "error")
        return redirect(url_for("owner.roles_permissions"))
    users_count = int(getattr(role, "users", None).count() if getattr(role, "users", None) is not None else 0)
    if users_count:
        flash(gettext("لا يمكن حذف دور ما زال مرتبطاً بمستخدمين. استخدم إلغاء التفعيل."), "error")
        return redirect(url_for("owner.roles_permissions"))
    try:
        before = _role_snapshot(role)
        with atomic_transaction("delete_role"):
            db.session.delete(role)
            db.session.flush()
        LoggingCore.log_audit("delete", "roles", role_id, {"before": before, "after": None})
        flash(gettext("تم حذف الدور بنجاح"), "success")
    except Exception as exc:
        flash(gettext(f"خطأ في حذف الدور: {safe_error(exc, context=__name__)}"), "error")
    return redirect(url_for("owner.roles_permissions"))


@owner_bp.route("/roles-permissions")
@owner_required
def roles_permissions():
    """صفحة الأدوار والصلاحيات — بيانات حقيقية من قاعدة البيانات."""
    return _role_form_context()
