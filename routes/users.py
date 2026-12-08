"""User management routes — list, create, edit, activate, delete."""

from __future__ import annotations

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_babel import gettext
from flask_login import current_user, login_required
from werkzeug.exceptions import HTTPException

from extensions import db, limiter
from models import User
from services.logging_core import LoggingCore
from services.user_service import UserService
from utils.auth_helpers import (
    enforce_company_user_tenant,
    is_global_owner_user,
    is_platform_authority,
    is_platform_role_slug,
    role_level_for,
    role_level_for_user,
)
from utils.branching import branch_scope_id_for, role_requires_branch
from utils.db_safety import atomic_transaction
from utils.decorators import permission_required
from utils.error_messages import ErrorMessages, safe_error
from utils.field_validators import (
    FieldValidationError,
    normalize_phone_optional,
    normalize_user_email_required,
)
from utils.password_validator import PasswordValidator
from utils.structured_logging import log_mutation
from utils.tenant_limits import TenantLimitError, check_users_limit
from utils.tenanting import assign_tenant_id, get_active_tenant_id, scoped_user_query
from utils.username_policy import (
    is_platform_reserved,
    tenant_username_prefix,
    validate_username_for_user,
)

users_bp = Blueprint("users", __name__, url_prefix="/users")


def _available_branches():
    return UserService.available_branches(current_user)


def _clean_branch_id(raw_value):
    if raw_value in (None, "", "None"):
        return None
    return int(raw_value)


def _username_example():
    tid = get_active_tenant_id(current_user)
    tenant = UserService.get_tenant(tid)
    prefix = tenant_username_prefix(tenant) if tenant else "CODE"
    return f"{prefix}_ahmad"


def _validate_user_branch(role_id, branch_id):
    role = UserService.get_role(role_id)
    if not role:
        raise ValueError(gettext("يرجى اختيار الدور الوظيفي."))

    if role_requires_branch(role):
        if not branch_id:
            raise ValueError(gettext("يجب ربط هذا المستخدم بفرع محدد."))
        if not any(branch.id == branch_id for branch in _available_branches()):
            raise ValueError(gettext("الفرع المحدد خارج نطاقك أو غير نشط."))
    return role


def _ensure_user_in_scope(user):
    scoped_branch_id = branch_scope_id_for(current_user)
    if scoped_branch_id is None:
        return user
    if getattr(user, "branch_id", None) != scoped_branch_id:
        abort(403)
    return user


def _assert_tenant_user_scope(role, *, branch_id=None, allowed_roles=None, target_tenant_id=None):
    """Fail-closed boundary for user create/update inside a tenant.

    A tenant user (including a tenant-scoped owner) may only assign a role that
    is visible at their level for their own tenant, only to their own tenant,
    and only inside their own branch. Platform authority is never granted here:
    owner / developer / super_admin roles and ``is_owner`` are refused outright.
    The platform owner uses ``routes/owner/users.py`` instead and is unaffected.
    """
    if is_global_owner_user(current_user) or is_platform_authority(current_user):
        abort(403, description="platform-authority-not-allowed-in-tenant-surface")
    tid = get_active_tenant_id(current_user)
    if not tid:
        abort(403, description="no-active-tenant")
    if target_tenant_id is not None and int(target_tenant_id) != int(tid):
        abort(403, description="foreign-tenant")

    slug = getattr(role, "slug", None)
    if role is None or is_platform_role_slug(slug):
        # The raw slug stays in the log; the page gets an Arabic sentence.
        current_app.logger.warning("platform role refused on tenant user surface: %s", slug)
        abort(403, description=gettext("لا يمكن إسناد دور منصة (مثل super_admin) لمستخدم تينانت."))
    if allowed_roles is not None and role.id not in {getattr(r, "id", None) for r in allowed_roles}:
        current_app.logger.warning("role out of scope: %s (id=%s)", slug, role.id)
        abort(403, description=gettext("الدور المختار خارج نطاق صلاحياتك."))

    scoped_branch_id = branch_scope_id_for(current_user)
    if branch_id is not None:
        if scoped_branch_id is not None and int(branch_id) != int(scoped_branch_id):
            abort(403, description="foreign-branch")
        if not any(getattr(b, "id", None) == int(branch_id) for b in _available_branches()):
            abort(403, description="branch-not-available")
    return role


def _resolve_and_validate_user_form(
    *,
    role_id,
    branch_id,
    password,
    current_level,
    roles,
    target_tenant_id,
    password_required,
):
    """Single fail-closed guard shared by tenant user create and edit.

    Both surfaces must resolve the role and apply the *same* anti-escalation
    boundary before any write: platform roles (owner / developer / super_admin),
    a platform-authority actor, a foreign tenant, an out-of-scope branch, and a
    role outside the actor's level or tenant feature scope all abort 403 via
    ``_assert_tenant_user_scope``. The per-role branch rule and the actor's level
    ceiling are enforced here too, as is password validation (mandatory on
    create, optional on edit).

    Returns ``(role, error_message)``. ``error_message`` is Arabic text for the
    caller to flash and re-render; ``HTTPException`` (403) and ``ValueError``
    (branch rules) propagate unchanged so the caller keeps its existing 403 and
    generic-error handling.
    """
    target_role = UserService.get_role(role_id)
    if target_role is None:
        return None, gettext("يرجى اختيار الدور الوظيفي.")

    _assert_tenant_user_scope(
        target_role,
        branch_id=branch_id,
        allowed_roles=roles,
        target_tenant_id=target_tenant_id,
    )
    role = _validate_user_branch(role_id, branch_id)

    if role_level_for(getattr(role, "slug", None)) > current_level:
        return None, gettext("لا يمكنك تعيين دور أعلى من دورك.")

    if password_required or password:
        is_valid, pwd_errors = PasswordValidator.validate(password or "")
        if not is_valid:
            return None, ErrorMessages.weak_password(pwd_errors)

    return role, None


def _create_form_context(roles, branches, form_values):
    return render_template(
        "users/create.html",
        roles=roles,
        branches=branches,
        form_data=form_values,
        username_example=_username_example(),
    )


@users_bp.route("/")
@login_required
@permission_required("manage_users")
def index():
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)
    search = request.args.get("search", "", type=str)
    # Deactivated users stay in the database for the audit trail. Without an
    # explicit filter they were unreachable from this page, so a manager could
    # neither find nor reactivate them. ``include_inactive`` is the legacy
    # boolean form of the same intent; ``status`` is the precise filter.
    include_inactive = request.args.get("include_inactive") in ("1", "true", "yes", "on")
    status = (request.args.get("status") or "").strip().lower()
    if status not in ("", "active", "inactive", "all"):
        status = ""
    if not status and include_inactive:
        status = "all"
    if not status:
        status = "active"

    query = scoped_user_query(exclude_owners=True)
    if status == "active":
        query = query.filter(User.is_active.is_(True))
    elif status == "inactive":
        query = query.filter(User.is_active.is_(False))
    scoped_branch_id = branch_scope_id_for(current_user)
    if scoped_branch_id is not None:
        query = query.filter(User.branch_id == scoped_branch_id)

    if search:
        search_filter = f"%{search}%"
        query = query.filter(
            db.or_(
                User.username.ilike(search_filter),
                User.email.ilike(search_filter),
                User.full_name.ilike(search_filter),
            ),
        )

    pagination = query.order_by(User.username).paginate(
        page=page,
        per_page=per_page,
        error_out=False,
    )

    return render_template(
        "users/index.html",
        users=pagination.items,
        pagination=pagination,
        status_filter=status,
        include_inactive=include_inactive,
    )


@users_bp.route("/create", methods=["GET", "POST"])
@login_required
@permission_required("manage_users")
@limiter.limit("10 per minute", methods=["POST"])
def create():
    current_level = role_level_for_user(current_user)
    roles = UserService.roles_visible_to_level(current_level, user=current_user)
    branches = _available_branches()
    default_form = {"is_active": "1"}

    if request.method == "POST":
        form_values = request.form.to_dict()
        form_values["is_active"] = request.form.get("is_active", "1")
        try:
            role_id = request.form.get("role_id", type=int)
            is_active = request.form.get("is_active", "1") == "1"
            branch_id = _clean_branch_id(request.form.get("branch_id"))
            # A new user always lands in the active tenant (assign_tenant_id
            # below); the form's tenant_id/is_owner values are deliberately never
            # read. The shared helper applies the same fail-closed boundary as
            # edit, including the target-tenant check.
            role, form_error = _resolve_and_validate_user_form(
                role_id=role_id,
                branch_id=branch_id,
                password=request.form.get("password"),
                current_level=current_level,
                roles=roles,
                target_tenant_id=get_active_tenant_id(current_user),
                password_required=True,
            )
            if form_error:
                flash(form_error, "danger")
                return _create_form_context(roles, branches, form_values)

            username = (request.form.get("username") or "").strip()
            if is_platform_reserved(username):
                flash(gettext("اسم المستخدم محجوز للمنصة (owner / azad)."), "danger")
                return _create_form_context(roles, branches, form_values)

            tid = get_active_tenant_id(current_user)
            tenant = UserService.get_tenant(tid)
            uname_err = validate_username_for_user(username, is_owner=False, tenant=tenant)
            if uname_err:
                prefix = tenant_username_prefix(tenant) if tenant else "CODE"
                flash(gettext(f"{uname_err}\nمثال: {prefix}_ahmad"), "danger")
                return _create_form_context(roles, branches, form_values)

            try:
                check_users_limit()
            except TenantLimitError as e:
                # The message is written for the user (limit, current count,
                # upgrade contact) - showing a crash reference instead hides
                # the one fact that lets them act. The exception may embed an
                # HTML link, which an escaped flash cannot render, so keep the
                # plain part and append the contact as a bare URL.
                plain = str(e).split("\n\n")[0]
                if TenantLimitError.wa_upgrade_link:
                    plain += " " + TenantLimitError.wa_upgrade_link
                flash(plain, "warning")
                return _create_form_context(roles, branches, form_values)

            conflict = UserService.find_username_conflict(username)
            if conflict:
                flash(gettext("اسم المستخدم مستخدم مسبقاً على مستوى النظام."), "danger")
                return _create_form_context(roles, branches, form_values)

            try:
                email = normalize_user_email_required(request.form.get("email"))
            except FieldValidationError as exc:
                flash(safe_error(exc, context=__name__), "danger")
                return _create_form_context(roles, branches, form_values)

            user = User(
                username=username,
                email=email,
                full_name=request.form.get("full_name"),
                full_name_ar=request.form.get("full_name_ar"),
                phone=normalize_phone_optional(request.form.get("phone")),
                role_id=role_id,
                branch_id=branch_id,
                is_owner=False,
                is_active=is_active,
            )

            password = request.form.get("password")
            user.set_password(password)
            assign_tenant_id(user)

            with atomic_transaction("user_creation"):
                db.session.add(user)
                db.session.flush()
                LoggingCore.log_audit("create", "users", user.id)

            log_mutation("create", "User", user.id, {"username": user.username})
            flash(gettext("تم إضافة المستخدم بنجاح!"), "success")
            return redirect(url_for("users.index"))

        except HTTPException:
            raise  # guard denials stay 403 instead of becoming a friendly re-render
        except Exception:
            current_app.logger.exception("User creation error")
            flash(ErrorMessages.create_failed("user"), "danger")
            return _create_form_context(roles, branches, form_values)

    return render_template(
        "users/create.html",
        roles=roles,
        branches=branches,
        form_data=default_form,
        username_example=_username_example(),
    )


@users_bp.route("/<int:id>")
@login_required
@permission_required("manage_users")
def view(**kwargs):
    record_id = kwargs.pop("id")
    user = UserService.get_scoped_non_owner_or_404(record_id, current_user)
    _ensure_user_in_scope(user)
    return render_template("users/view.html", user=user)


@users_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
@permission_required("manage_users")
@limiter.limit("10 per minute", methods=["POST"])
def edit(**kwargs):
    record_id = kwargs.pop("id")
    user = UserService.get_scoped_non_owner_or_404(record_id, current_user)
    _ensure_user_in_scope(user)

    current_level = role_level_for_user(current_user)
    roles = UserService.roles_visible_to_level(current_level, user=current_user)
    branches = _available_branches()

    if request.method == "POST":
        try:
            with atomic_transaction("user_update"):
                try:
                    user.email = normalize_user_email_required(request.form.get("email"))
                except FieldValidationError as exc:
                    flash(safe_error(exc, context=__name__), "danger")
                    return render_template("users/edit.html", user=user, roles=roles, branches=branches)
                user.full_name = request.form.get("full_name")
                user.full_name_ar = request.form.get("full_name_ar")
                user.phone = normalize_phone_optional(request.form.get("phone"))
                role_id = request.form.get("role_id", type=int)
                branch_id = _clean_branch_id(request.form.get("branch_id"))
                new_password = request.form.get("new_password")
                # Same fail-closed helper as create, with the target user's own
                # tenant so a cross-tenant edit is refused before any write.
                role, form_error = _resolve_and_validate_user_form(
                    role_id=role_id,
                    branch_id=branch_id,
                    password=new_password,
                    current_level=current_level,
                    roles=roles,
                    target_tenant_id=getattr(user, "tenant_id", None),
                    password_required=False,
                )
                if form_error:
                    flash(form_error, "danger")
                    return render_template("users/edit.html", user=user, roles=roles, branches=branches)

                user.role_id = role_id
                user.branch_id = branch_id
                enforce_company_user_tenant(user, role=role, is_owner=False)

                if new_password:
                    user.set_password(new_password)

                user.is_active = request.form.get("is_active") == "1"

                LoggingCore.log_audit("update", "users", user.id)

            flash(gettext("تم تحديث بيانات المستخدم بنجاح!"), "success")
            return redirect(url_for("users.index"))

        except HTTPException:
            raise
        except Exception as e:
            current_app.logger.error("Error updating user %s: %s", record_id, e)
            flash(ErrorMessages.update_failed("user"), "danger")
            return render_template("users/edit.html", user=user, roles=roles, branches=branches)

    return render_template("users/edit.html", user=user, roles=roles, branches=branches)


@users_bp.route("/<int:id>/toggle-active", methods=["POST"])
@login_required
@permission_required("manage_users")
def toggle_active(**kwargs):
    record_id = kwargs.pop("id")
    user = UserService.get_scoped_non_owner_or_404(record_id, current_user)
    _ensure_user_in_scope(user)

    with atomic_transaction("user_toggle_active"):
        user.is_active = not user.is_active
        LoggingCore.log_audit("toggle_active", "users", user.id)

    status_msg = gettext("تفعيل") if user.is_active else gettext("إلغاء تفعيل")
    flash(gettext(f'تم {status_msg} المستخدم "{user.username}" بنجاح!'), "success")

    return redirect(url_for("users.index"))


@users_bp.route("/<int:id>/delete", methods=["POST"])
@login_required
@permission_required("manage_users")
def delete(**kwargs):
    record_id = kwargs.pop("id")
    tid = get_active_tenant_id(current_user)
    user = UserService.get_scoped_non_owner_or_404(record_id, current_user)
    _ensure_user_in_scope(user)

    current_level = role_level_for_user(current_user)
    target_role = getattr(user, "role", None)
    target_slug = getattr(target_role, "slug", None) if target_role else None
    if role_level_for(target_slug) > current_level:
        flash(gettext("لا يمكنك حذف مستخدم بدور أعلى من دورك."), "danger")
        return redirect(url_for("users.index"))

    if user.id == current_user.id:
        flash(
            gettext("لا يمكنك حذف حسابك الخاص. اطلب من مدير آخر حذف حسابك إذا لزم الأمر."),
            "danger",
        )
        return redirect(url_for("users.index"))

    try:
        with atomic_transaction("user_delete"):
            sales_count = UserService.count_sales_for_seller(record_id, tid)

            has_sales = sales_count > 0
            if has_sales:
                user.is_active = False
                LoggingCore.log_audit("deactivate", "users", record_id)
            else:
                db.session.delete(user)
                LoggingCore.log_audit("delete", "users", record_id)

        if has_sales:
            flash(
                gettext(f'تم إلغاء تفعيل المستخدم "{user.username}" (لديه {sales_count} عملية مسجلة). ')
                + gettext("لا يمكن حذفه نهائياً للحفاظ على السجلات."),
                "warning",
            )
        else:
            flash(gettext(f'تم حذف المستخدم "{user.username}" نهائياً!'), "success")

        return redirect(url_for("users.index"))

    except Exception as e:
        current_app.logger.error("Error deleting user %s: %s", id, e)
        flash(ErrorMessages.delete_failed("user"), "danger")
        return redirect(url_for("users.index"))
