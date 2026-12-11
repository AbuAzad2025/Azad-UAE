import logging
from datetime import UTC
from functools import wraps
from typing import Any

from flask import abort, flash, g, redirect, request, session, url_for
from flask_login import current_user

from extensions import db
from models.enums import PermissionEnum, RoleEnum
from utils.auth_helpers import is_admin_surface_user, is_global_owner_user
from utils.branching import branch_scope_id_for, report_branch_scope_id_for
from utils.pos_features import POS_SUBFEATURES, plan_meets, pos_feature_enabled

TWO_FACTOR_SESSION_KEY = "twofa_verified"
# Set when an account created with ``force_password_reset=True`` logs in for
# the first time; the app factory keeps the user on the change-password form.
FORCE_PASSWORD_RESET_SESSION_KEY = "force_password_reset_user"


def _is_restored_remember_session() -> bool:
    """True when the identity came from a remember-cookie, not a password entry.

    Flask-Login marks a cookie-restored session ``_fresh = False``. A TOTP
    challenge also refreshes the session (see ``auth.verify_2fa``), so this
    stays false once the second factor has actually been answered.
    """
    return session.get("_fresh") is False


def _two_factor_challenge_missing(user) -> bool:
    return getattr(user, "two_factor_enabled", False) is True and (
        not session.get(TWO_FACTOR_SESSION_KEY) or _is_restored_remember_session()
    )


def _role_is_active(user) -> bool:
    """A retired role grants no authority, even through a decorator bypass.

    Role.is_active is the soft-retirement flag. The strict ``is False`` test
    keeps legacy/mock principals (which have no real boolean there) working,
    while a real deactivated role is refused everywhere authority is derived
    from the role.
    """
    role = getattr(user, "role", None)
    if role is None:
        return True
    return getattr(role, "is_active", True) is not False


def _deny_inactive_role():
    from flask_babel import gettext

    reason = gettext("هذا الدور غير نشط ولا يمكن استخدام صلاحياته.")
    g.denial_reason = reason
    flash(reason, "danger")
    abort(403)


def _tenant_admin_surface_user(user) -> bool:
    """Tenant super_admin keeps tenant admin surfaces after the split.

    ``is_admin_surface_user`` is now the *platform* predicate (tenantless
    only). A super_admin attached to a company is still that company's admin;
    granting it here keeps the strict platform predicate honest without
    locking a legitimate company administrator out of ledger administration.
    """
    if getattr(user, "tenant_id", None) is None:
        return False
    role = getattr(user, "role", None)
    return bool(role and getattr(role, "slug", None) == RoleEnum.SUPER_ADMIN.value)


def two_factor_required(f):
    """Sensitive surfaces: accounts enrolled in TOTP must have passed the
    6-digit challenge in this session (login or setup confirmation).

    Sessions restored via remember-cookie without a challenge are sent to
    /auth/verify-2fa. Mock/anonymous principals without a real boolean flag
    pass untouched so non-2FA surfaces are unaffected.
    """

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if current_user.is_authenticated and _two_factor_challenge_missing(current_user):
            return redirect(url_for("auth.verify_2fa"))
        return f(*args, **kwargs)

    return decorated_function


def owner_two_factor_before_request():
    """Blueprint-level 2FA gate for ``owner_bp``.

    Register this directly as ``@owner_bp.before_request`` so *every* route in
    the owner panel — not just the two that currently carry the decorator —
    re-challenges an enrolled platform owner. Tenant surfaces sharing the
    blueprint (e.g. the company dashboard) and anonymous requests are left to
    their own guards. Break-glass master logins are exempt because the login
    path stamps the challenge marker for them.
    """
    if not current_user.is_authenticated:
        return None
    if not is_global_owner_user(current_user):
        return None
    if not _two_factor_challenge_missing(current_user):
        return None
    target = request.full_path if request.query_string else request.path
    logging.getLogger(__name__).info(
        "Owner panel 2FA challenge required for user %s", getattr(current_user, "username", "?")
    )
    return redirect(url_for("auth.verify_2fa", next=target))


def owner_two_factor_required(f):
    """Per-route form of :func:`owner_two_factor_before_request`."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        denied = owner_two_factor_before_request()
        if denied is not None:
            return denied
        return f(*args, **kwargs)

    decorated_function._required_guard = "owner_two_factor"
    return decorated_function


def branch_scope_id():
    """يرجع branch_id لأي مستخدم غير عالمي لتطبيق عزل البيانات حسب الفرع."""
    return branch_scope_id_for(current_user)


def report_branch_scope_id():
    """نطاق الفرع في التقارير — المستخدم العالمي يبدأ من فرعه الافتراضي."""
    return report_branch_scope_id_for(current_user)


def permission_required(permission_code):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not current_user.is_authenticated:
                flash("الرجاء تسجيل الدخول أولاً", "warning")
                return redirect(url_for("auth.login"))

            if not _role_is_active(current_user):
                return _deny_inactive_role()

            if is_global_owner_user(current_user):
                return f(*args, **kwargs)

            code = permission_code.value if isinstance(permission_code, PermissionEnum) else permission_code
            if not current_user.has_permission(code):
                reason = f"ليس لديك صلاحية للوصول لهذه الصفحة — الصلاحية المطلوبة: {code}"
                flash(reason, "danger")
                g.denial_reason = reason
                abort(403)

            return f(*args, **kwargs)

        decorated_function._required_permission = (
            permission_code.value if isinstance(permission_code, PermissionEnum) else permission_code
        )
        return decorated_function

    return decorator


def any_permission_required(*permission_codes):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not current_user.is_authenticated:
                flash("الرجاء تسجيل الدخول أولاً", "warning")
                return redirect(url_for("auth.login"))

            if not _role_is_active(current_user):
                return _deny_inactive_role()

            if is_global_owner_user(current_user):
                return f(*args, **kwargs)

            codes = [c.value if isinstance(c, PermissionEnum) else c for c in permission_codes if c]
            allowed = any(current_user.has_permission(code) for code in codes)
            if not allowed:
                reason = f"ليس لديك صلاحية للوصول لهذه الصفحة — الصلاحية المطلوبة: {' / '.join(codes)}"
                flash(reason, "danger")
                g.denial_reason = reason
                abort(403)

            return f(*args, **kwargs)

        return decorated_function

    return decorator


def admin_required(f):
    """لوحات الإدارة الحساسة: owner و super_admin فقط."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            if request.path.startswith("/owner/"):
                abort(404)
            flash("الرجاء تسجيل الدخول أولاً", "warning")
            return redirect(url_for("auth.login"))

        if not _role_is_active(current_user):
            return _deny_inactive_role()
        if not (is_admin_surface_user(current_user) or _tenant_admin_surface_user(current_user)):
            flash("هذه الصفحة للإدارة فقط", "danger")
            abort(403)

        return f(*args, **kwargs)

    decorated_function._required_guard = "admin"
    return decorated_function


def finance_admin_required(f):
    """Tenant finance admin surfaces (ledger admin dashboards/reports).

    Owner and super-admin keep global access; a company manager or accountant
    may use the tenant-scoped ledger admin pages. Cashier, seller and inventory
    roles never reach them.
    """
    finance_roles = {RoleEnum.MANAGER.value, RoleEnum.ACCOUNTANT.value}

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            flash("الرجاء تسجيل الدخول أولاً", "warning")
            return redirect(url_for("auth.login"))
        if not _role_is_active(current_user):
            return _deny_inactive_role()
        if (
            is_global_owner_user(current_user)
            or is_admin_surface_user(current_user)
            or _tenant_admin_surface_user(current_user)
        ):
            return f(*args, **kwargs)
        role = getattr(current_user, "role", None)
        slug = getattr(role, "slug", None) if role else None
        if slug in finance_roles:
            return f(*args, **kwargs)
        flash("هذه الصفحة للإدارة المالية فقط", "danger")
        abort(403)

    decorated_function._required_guard = "finance_admin"
    return decorated_function


def seller_or_above(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            if request.path.startswith("/owner/"):
                abort(404)
            flash("الرجاء تسجيل الدخول أولاً", "warning")
            return redirect(url_for("auth.login"))

        if not _role_is_active(current_user):
            return _deny_inactive_role()

        from utils.constants import ROLE_LEVELS

        user_slug = getattr(getattr(current_user, "role", None), "slug", None)
        user_level = ROLE_LEVELS.get(str(user_slug or ""), 0)
        if user_level < ROLE_LEVELS.get("seller", 10):
            flash("ليس لديك صلاحية للوصول لهذه الصفحة", "danger")
            abort(403)

        return f(*args, **kwargs)

    return decorated_function


def super_admin_required(f):
    """مطابق لـ admin_required: owner و super_admin فقط."""
    return admin_required(f)


def _owner_ip_allowed() -> bool:
    """Owner IP whitelist gate (SystemSettings.owner_whitelist_ips).

    An empty/unset list allows everyone (gate off, historical behavior).
    Fail-open on infrastructure errors: a settings-load hiccup must not
    brick the owner panel; the list itself is owner-managed on the
    (exempt) whitelist page.
    """
    try:
        import json

        from models.system_settings import SystemSettings

        raw = SystemSettings.get_current().owner_whitelist_ips
        if isinstance(raw, list):
            entries = [str(e.get("ip", "")).strip() for e in raw if isinstance(e, dict)]
        elif raw:
            parsed = json.loads(raw)
            entries = (
                [str(e.get("ip", "")).strip() for e in parsed if isinstance(e, dict)]
                if isinstance(parsed, list)
                else []
            )
        else:
            entries = []
        entries = [e for e in entries if e]
        if not entries:
            return True
        return (request.remote_addr or "") in entries
    except Exception:
        logging.getLogger(__name__).debug("Owner IP whitelist check failed; allowing request", exc_info=True)
        return True


def owner_required(f):
    """لوحة المالك: owner أو developer فقط."""
    denial_text = "هذه الصفحة مخصصة لمالك المنصة فقط وليست متاحة لحسابك."

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            flash(denial_text, "warning")
            g.denial_reason = denial_text
            abort(404)

        # A retired role grants no authority. The one deliberate exception is
        # the tenantless platform owner: they must still be able to reach the
        # owner panel to reactivate a role they retired by mistake.
        owner_recovery = getattr(current_user, "is_owner", False) and getattr(current_user, "tenant_id", None) is None
        if not _role_is_active(current_user) and not owner_recovery:
            flash(denial_text, "danger")
            g.denial_reason = denial_text
            abort(404)

        if not is_global_owner_user(current_user):
            flash(denial_text, "danger")
            g.denial_reason = denial_text
            abort(404)

        # IP whitelist gate: the management endpoints themselves stay
        # reachable so a stale/misconfigured list can always be repaired
        # from an authenticated session (break-glass stays confined to
        # the master-login allowlist).
        if request.endpoint not in ("owner.ip_whitelist", "owner.delete_ip_whitelist") and not _owner_ip_allowed():
            denial = "عنوان IP هذا غير مسموح له بالوصول إلى لوحة المالك."
            flash(denial, "danger")
            g.denial_reason = denial
            abort(404)

        return f(*args, **kwargs)

    decorated_function._required_guard = "global_owner"
    return decorated_function


def owner_only(f):
    """قفل صلاحيات المالك فقط - Owner-only access control.
    Returns 403 (not redirect) for unauthenticated requests so the
    owner-panel URL space is not revealed to anonymous clients.
    """

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(403)
        # Same predicate as owner_required: a tenant-scoped is_owner user
        # must not reach platform-wide surfaces (vault, fees, packages).
        from utils.auth_helpers import is_global_owner_user

        owner_recovery = getattr(current_user, "is_owner", False) and getattr(current_user, "tenant_id", None) is None
        if not _role_is_active(current_user) and not owner_recovery:
            abort(403)
        if not is_global_owner_user(current_user):
            abort(403)
        if not _owner_ip_allowed():
            abort(403)
        return f(*args, **kwargs)

    return decorated_function


def company_admin_required(f):
    """Tenant company admin surface — super_admin or manager with active tenant."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            if request.path.startswith("/owner/"):
                abort(404)
            flash("الرجاء تسجيل الدخول أولاً", "warning")
            return redirect(url_for("auth.login"))

        if not _role_is_active(current_user):
            return _deny_inactive_role()

        # The platform owner is the developer: no tenant surface is hidden
        # from them. Tenant-scoped pages render with the owner's own context.
        if is_global_owner_user(current_user):
            return f(*args, **kwargs)

        from utils.tenanting import get_active_tenant_id

        slug = getattr(getattr(current_user, "role", None), "slug", None)
        if slug not in RoleEnum.company_admin_values() and not current_user.is_super_admin():
            abort(403)
        if not get_active_tenant_id(current_user):
            abort(403)

        return f(*args, **kwargs)

    decorated_function._required_guard = "company_admin"
    return decorated_function


def owner_or_company_admin(f):
    """Platform owner/developer or tenant super_admin/manager."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            if request.path.startswith("/owner/"):
                abort(404)
            flash("الرجاء تسجيل الدخول أولاً", "warning")
            return redirect(url_for("auth.login"))

        if not _role_is_active(current_user):
            return _deny_inactive_role()

        if is_global_owner_user(current_user):
            return f(*args, **kwargs)

        from utils.tenanting import get_active_tenant_id

        slug = getattr(getattr(current_user, "role", None), "slug", None)
        if slug in RoleEnum.company_admin_values() or current_user.is_super_admin():
            if get_active_tenant_id(current_user):
                return f(*args, **kwargs)
        abort(403)

    decorated_function._required_guard = "owner_or_company_admin"
    return decorated_function


def branch_manager_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(404)

        if not _role_is_active(current_user):
            return _deny_inactive_role()

        if not (
            current_user.is_owner
            or current_user.is_super_admin()
            or (
                getattr(current_user, "role", None)
                and getattr(current_user.role, "slug", None) == RoleEnum.BRANCH_MANAGER.value
            )
        ):
            flash("هذه الصفحة لمدراء الفروع فقط", "danger")
            abort(403)

        return f(*args, **kwargs)

    return decorated_function


def accountant_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(404)

        if not _role_is_active(current_user):
            return _deny_inactive_role()

        if not (
            current_user.is_owner
            or current_user.is_super_admin()
            or (
                getattr(current_user, "role", None)
                and getattr(current_user.role, "slug", None) in RoleEnum.financial_values()
            )
        ):
            flash("هذه الصفحة للمحاسبين فقط", "danger")
            abort(403)

        return f(*args, **kwargs)

    return decorated_function


# ── SaaS subscription feature gate ────────────────────────────────────
# Blocks a route when the active tenant has a feature disabled or its
# subscription plan is lower than the required tier.
#
# Usage:
#   @require_subscription_feature('pos')
#   @require_subscription_feature('enterprise')

# Known `enable_*` boolean columns on the Tenant model.
_FEATURE_COLUMNS = frozenset(
    {
        "multi_warehouse",
        "multi_currency",
        "gl",
        "ai",
        "reports",
        "api",
        "pos",
        "payroll",
        "cheques",
        "expenses",
        "store",
        "partners",
        "donations",
        "maintenance",
        "shipments",
        "fixed_assets",
        "warranty_tracking",
        "bank_reconciliation",
        "azad_platform",
        "campaigns",
        # POS Phase 4 — SaaS sub-feature flags (nullable: NULL inherits the
        # plan-level default via utils/pos_features).
        "pos_promotions",
        "pos_multi_tender",
        "pos_returns",
        "pos_shifts",
    }
)


def require_subscription_feature(feature_name: str):
    """Gate a route by tenant feature flag or subscription plan.

    Feature names like 'pos', 'ai', 'payroll' map to the corresponding
    ``Tenant.enable_<name>`` column.
    Plan names ('pro', 'enterprise') require at least that plan tier.
    """

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            from models.tenant import Tenant
            from utils.tenanting import get_active_tenant_id

            tid = get_active_tenant_id()
            if not tid:
                # Platform owner has no tenant context; feature flags do not
                # apply to the owner plane (same rule as install_feature_gate).
                from utils.auth_helpers import is_global_owner_user

                if is_global_owner_user(current_user):
                    return f(*args, **kwargs)
                abort(403, description="لا يوجد مستأجر نشط")
            tenant = db.session.get(Tenant, int(tid))
            if not tenant:
                abort(403, description="المستأجر غير موجود")

            col = f"enable_{feature_name}"
            if col.replace("enable_", "") in _FEATURE_COLUMNS:
                value = getattr(tenant, col, True)
                if value is None and feature_name in POS_SUBFEATURES:
                    # Nullable POS sub-feature: NULL inherits the plan default.
                    value = pos_feature_enabled(tenant, feature_name)
                if not value:
                    abort(403, description=f'ميزة "{feature_name}" غير مفعلة لهذا الحساب')
                return f(*args, **kwargs)

            if feature_name in ("pro", "enterprise"):
                if not plan_meets(tenant.subscription_plan, feature_name):
                    abort(403, description=f"هذه الميزة تتطلب خطة {feature_name}")
                return f(*args, **kwargs)

            return f(*args, **kwargs)

        return wrapper

    return decorator


# ── External POS / API-key authentication decorator ──────────────────────
# Validates X-API-Key / X-API-Secret headers, resolves tenant, sets
# g.active_tenant_id so existing ORM auto-scoping (tenant_orm.py) fires
# with zero duplicated security code.


def _api_key_entitlement_denial(api_key):
    """Return a 403 when the key's tenant has no external-API entitlement."""
    from flask import jsonify

    from extensions import db
    from utils.tenanting import without_tenant_scope

    with without_tenant_scope():
        from models.tenant import Tenant

        tenant = db.session.get(Tenant, int(api_key.tenant_id))
    if tenant is None or not bool(getattr(tenant, "enable_api", False)):
        return jsonify({"ok": False, "error": "FEATURE_LOCKED", "feature": "api"}), 403
    return None


def _track_api_key_usage(api_key) -> None:
    """Increment usage in a savepoint; never end the caller's transaction."""
    from contextlib import suppress
    from datetime import datetime

    from extensions import db

    savepoint = None
    try:
        savepoint = db.session.begin_nested()
        api_key.last_used = datetime.now(UTC)
        api_key.usage_count = (api_key.usage_count or 0) + 1
        db.session.flush()
        savepoint.commit()
        savepoint = None
    except Exception as exc:
        if savepoint is not None:
            with suppress(Exception):
                savepoint.rollback()
        with suppress(Exception):
            db.session.expire(api_key, ["last_used", "usage_count"])
        logging.getLogger(__name__).warning(
            "API key usage tracking failed for api_key_id=%s: %s",
            api_key.id,
            exc,
        )


def api_key_required(scope="read"):
    """Require a valid tenant-scoped API key for external integrations (POS sync)."""

    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):

            from flask import g, jsonify, request

            from extensions import db
            from utils.tenanting import get_tenant_status, without_tenant_scope

            raw_key = (request.headers.get("X-API-Key") or "").strip()
            raw_secret = (request.headers.get("X-API-Secret") or "").strip()

            if not raw_key or not raw_secret:
                return jsonify({"ok": False, "error": "Missing API credentials"}), 401

            with without_tenant_scope():
                from models import APIKey

                api_key = db.session.query(APIKey).filter_by(key=raw_key, secret=raw_secret, is_active=True).first()

            if not api_key:
                return jsonify({"ok": False, "error": "Invalid or inactive API key"}), 403

            # Tenant-scoped keys only (platform-level keys lack tenant_id)
            if api_key.tenant_id is None:
                return jsonify({"ok": False, "error": "API key not bound to a tenant"}), 403

            # Scope check
            key_scope = getattr(api_key, "scope", "write") or "write"
            if scope == "write" and key_scope == "read":
                return jsonify({"ok": False, "error": "Read-only API key"}), 403

            # Tenant health check (suspension, subscription expiry)
            status = get_tenant_status(api_key.tenant_id)
            if not status["ok"]:
                return (
                    jsonify({"ok": False, "error": status.get("reason") or "Tenant inactive"}),
                    403,
                )

            # External API access is a package entitlement; this decorator only
            # guards key-authenticated integrations. Session /api/*, /health and
            # UI routes never pass through it and work on every plan.
            denial = _api_key_entitlement_denial(api_key)
            if denial is not None:
                return denial

            g.active_tenant_id = api_key.tenant_id
            _track_api_key_usage(api_key)
            return f(*args, **kwargs)

        return decorated_function

    return decorator


# ── Resource-limit enforcement decorator ──────────────────────────────
# Calls ``utils/tenant_limits.py`` convenience helpers before the route
# executes.  Raises HTTP 403 with a user-facing message when the limit
# is exceeded.
#
# Usage:
#   @enforce_resource_limit('users')
#   @enforce_resource_limit('invoices_monthly')

_LIMIT_CHECKERS: dict[str, Any] = {}


def _load_limit_checkers():
    """Lazy-populate the limit-checker mapping (avoids import cycles)."""
    if _LIMIT_CHECKERS:
        return
    from utils.tenant_limits import (
        check_branches_limit,
        check_customers_limit,
        check_invoices_monthly_limit,
        check_products_limit,
        check_sales_monthly_limit,
        check_storage_limit,
        check_suppliers_limit,
        check_users_limit,
        check_warehouses_limit,
    )

    _LIMIT_CHECKERS["users"] = check_users_limit
    _LIMIT_CHECKERS["branches"] = check_branches_limit
    _LIMIT_CHECKERS["warehouses"] = check_warehouses_limit
    _LIMIT_CHECKERS["products"] = check_products_limit
    _LIMIT_CHECKERS["customers"] = check_customers_limit
    _LIMIT_CHECKERS["suppliers"] = check_suppliers_limit
    _LIMIT_CHECKERS["sales_monthly"] = check_sales_monthly_limit
    _LIMIT_CHECKERS["invoices_monthly"] = check_invoices_monthly_limit
    _LIMIT_CHECKERS["storage"] = check_storage_limit


def enforce_resource_limit(resource_name: str):
    """Gate a route by tenant resource quota (e.g. 'users', 'invoices_monthly').

    The underlying ``check_*_limit()`` raises ``TenantLimitError`` when the
    limit would be exceeded; this decorator translates it into HTTP 403 so
    both web and API routes receive a consistent response.
    """

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            _load_limit_checkers()
            checker = _LIMIT_CHECKERS.get(resource_name)
            if checker is not None:
                from utils.tenant_limits import TenantLimitError

                try:
                    checker()
                except TenantLimitError as e:
                    abort(403, description=str(e))
            return f(*args, **kwargs)

        return wrapper

    return decorator
