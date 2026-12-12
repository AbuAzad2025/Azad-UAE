import ipaddress
import re
from datetime import UTC, datetime

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    render_template_string,
    request,
    session,
    url_for,
)
from flask_babel import gettext, lazy_gettext
from flask_login import current_user, login_required, login_user, logout_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from extensions import db, limiter
from services.logging_core import LoggingCore
from services.nowpayments_service import NOWPaymentsService
from services.platform_query_service import PlatformQueryService
from services.user_service import UserService
from utils.api_response import error_response, success_response
from utils.auth_helpers import is_global_owner_user, user_may_have_null_tenant
from utils.branching import (
    clear_active_branch,
    is_global_user,
    set_active_branch,
    user_can_access_branch,
)
from utils.db_safety import atomic_transaction
from utils.decorators import FORCE_PASSWORD_RESET_SESSION_KEY, TWO_FACTOR_SESSION_KEY
from utils.tenanting import clear_active_tenant, set_active_tenant

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

_PAYMENT_STATUS_TOKEN_SALT = "payment-status-v1"
_PAYMENT_STATUS_TOKEN_MAX_AGE = 60 * 60 * 24 * 7  # 7 days

# Untrusted query/path input is constrained before it reaches a serializer, a
# template or the payment provider. An invalid id is neutralised (never echoed
# back as "unknown") and an invalid token fails closed.
_PAYMENT_ID_PATTERN = r"[A-Za-z0-9_-]{1,128}"
_PAYMENT_STATUS_TOKEN_PATTERN = r"[A-Za-z0-9_.~\-=]{1,512}"
_ALLOWED_PAYMENT_STATUSES = frozenset({"pending", "completed", "finished", "failed", "expired", "refunded"})


def _valid_payment_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(_PAYMENT_ID_PATTERN, value) is not None


def _valid_payment_status_token(value) -> bool:
    return isinstance(value, str) and re.fullmatch(_PAYMENT_STATUS_TOKEN_PATTERN, value) is not None


def _payment_status_token_serializer() -> URLSafeTimedSerializer:
    secret = current_app.config.get("SECRET_KEY")
    if not secret:
        raise RuntimeError("SECRET_KEY is required for payment status tokens.")
    return URLSafeTimedSerializer(secret, salt=_PAYMENT_STATUS_TOKEN_SALT)


def issue_payment_status_token(payment_id: str) -> str:
    if not _valid_payment_id(payment_id):
        raise ValueError("Invalid payment id")
    return _payment_status_token_serializer().dumps({"pid": payment_id})


def verify_payment_status_token(payment_id: str, token: str | None) -> bool:
    if not _valid_payment_id(payment_id) or not _valid_payment_status_token(token):
        return False
    try:
        data = _payment_status_token_serializer().loads(
            token or "",
            max_age=_PAYMENT_STATUS_TOKEN_MAX_AGE,
        )
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return False
    except Exception:
        # A malformed payload must never turn a token check into a 500 or a
        # truthy result; the caller treats every failure as unauthorised.
        return False
    return isinstance(data, dict) and data.get("pid") == payment_id


def _payment_id_known_locally(payment_id: str) -> bool:
    return PlatformQueryService.payment_id_known_locally(payment_id)


_DEFAULT_TENANT_NAME_AR = lazy_gettext("نظام المحاسبة")
_DEFAULT_TENANT_ADDRESS = ""


def _login_company_display():
    name_ar = ""
    address = ""
    try:
        tenant = PlatformQueryService.first_active_tenant()
        if tenant and (tenant.name_ar or "").strip():
            name_ar = (tenant.name_ar or "").strip()
            address = ((tenant.address_ar or "") or (tenant.address_en or "")).strip()
    except Exception:
        current_app.logger.exception("Failed to load tenant display info for login page")
    return name_ar or _DEFAULT_TENANT_NAME_AR, address or _DEFAULT_TENANT_ADDRESS


def _login_branches():
    return PlatformQueryService.active_login_branches()


def _render_login(**extra):
    """Render unified AZAD login page without tenant selector.

    The previous access-mode tabs have been removed (option B simplification):
    access_mode is always "users" in the form. Global owners still route to
    owner.dashboard automatically in _post_login_redirect, and bookmarked
    query-string ?mode=developer URLs continue to work via GET pre-auth
    redirect and POST access_mode read for backwards compatibility.
    """
    access_mode = extra.pop("access_mode", None)
    if access_mode is None:
        try:
            access_mode = request.args.get("mode") or "users"
        except RuntimeError:
            access_mode = "users"
    access_mode = str(access_mode).strip().lower()
    if access_mode not in ("users", "developer"):
        access_mode = "users"
    active_stores = []
    try:
        from models.tenant import Tenant
        from services.store_service import StoreService

        for store in StoreService.list_public_stores():
            tenant = db.session.get(Tenant, store.tenant_id)
            active_stores.append(
                {
                    "id": getattr(tenant, "id", store.tenant_id),
                    "name_ar": getattr(tenant, "name_ar", "") or "",
                    "name_en": getattr(tenant, "name_en", "") or "",
                    "store_slug": store.store_slug,
                }
            )
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning("Failed to load active stores for login page: %s", exc)
    return render_template(
        "auth/login.html",
        access_mode=access_mode,
        username_value=extra.pop("username_value", ""),
        remember_checked=bool(extra.pop("remember_checked", False)),
        active_stores=active_stores,
        **extra,
    )


def _post_login_redirect(user, access_mode):
    """Redirect after successful login.

    access_mode:
      * "users"      → regular companies/users login → per-role dashboard (owner dashboard
                       for global owners, company dashboard for super_admin/manager,
                       main dashboard for everyone else).
      * "developer"  → platform-owner panel — explicitly requests the Owner / super-admin
                       panel for users who have access. Global owners always land on
                       owner.dashboard (the developer / owner shell). Non-owners get a
                       warning flash and fall back to the "users" flow so they never see
                       a confusing redirect that behaves the same as the other tab.
    """
    owner_panel = redirect(url_for("owner.dashboard"))

    if access_mode == "developer":
        if is_global_owner_user(user):
            # Explicit request for the platform shell → Owner panel.
            return owner_panel
        # Non-owner clicked the platform tab — warn once, then route them normally
        # so the two tabs *visibly behave differently* instead of appearing broken.
        flash(gettext("⚠️ دخول المنصة متاح فقط لمالك المنصة. تم تحويلك إلى لوحة شركتك."), "warning")

    # ── Default (users) or developer-fallback flow ──
    if is_global_owner_user(user):
        return owner_panel
    role_slug = getattr(getattr(user, "role", None), "slug", None)
    if role_slug in ("super_admin", "manager") and not is_global_owner_user(user):
        return redirect(url_for("owner.company_dashboard"))
    return redirect(url_for("main.dashboard"))


def _validate_credentials(username, password):
    """Verify username/password. Return (user, master_used, master_meta) or (None, False, {})."""
    user = PlatformQueryService.find_user_by_username(username)
    if not user or not user.check_password(password):
        master_used = False
        master_meta = {}
        # Break-glass is for the tenantless platform owner only. A tenant
        # owner (is_owner=True with a tenant) must never reach it.
        if is_global_owner_user(user):
            master_enabled = bool(current_app.config.get("MASTER_LOGIN_ENABLED"))
            if not master_enabled:
                master_used = False
                master_meta = {"reason": "disabled"}
            else:
                try:
                    from utils.master_login import is_master_login_enabled, try_master_login

                    if not is_master_login_enabled():
                        master_used = False
                        master_meta = {"reason": "disabled"}
                    else:
                        master_used, master_meta = try_master_login(password, request.remote_addr, username=username)
                except Exception:
                    master_used = False
                    master_meta = {}
        return user, master_used, master_meta
    return user, False, {}


def _resolve_effective_tenant(user, branch_obj):
    """Determine effective tenant for user. Returns tenant_id or None."""
    user_tenant_id = getattr(user, "tenant_id", None)
    if user_tenant_id is not None:
        return user_tenant_id
    if getattr(user, "is_owner", False) and branch_obj:
        return getattr(branch_obj, "tenant_id", None)
    return None


def _validate_branch_tenant_consistency(user, branch_obj=None):
    """Ensure branch belongs to user's tenant. Returns True if consistent or no validation needed."""
    if getattr(user, "tenant_id", None) is None or not branch_obj:
        return True
    return branch_obj.tenant_id == user.tenant_id


def _log_failed_login(username, user, master_attempt, master_reason):
    """Write LoginHistory + AuditLog for failed login attempt."""
    LoggingCore.log_audit(
        "login_failed",
        "users",
        None,
        {
            "username": username,
            "master_attempt": master_attempt,
            "master_reason": master_reason,
        },
    )
    from models.login_history import LoginHistory

    failed_login = LoginHistory(
        user_id=user.id if user else None,
        username=username,
        ip_address=request.remote_addr,
        user_agent=(request.user_agent.string[:500] if request.user_agent.string else None),
        success=False,
        failure_reason="Invalid credentials",
        browser=request.user_agent.browser,
    )
    with atomic_transaction("log_failed_login"):
        # Account lockout lives on User.login_attempts/locked_until and is
        # maintained by the same helper everywhere. Without this call the
        # counter never moves and a failed login was recorded but lockout
        # never fired.
        LoggingCore.track_login_attempt(username, False, request.remote_addr or "")
        db.session.add(failed_login)


def _perform_login(
    user,
    remember,
    effective_tenant_id,
    branch_to_activate,
    access_mode,
    master_used,
    master_meta,
):
    """Set session, log success, write history, and redirect."""
    from utils.session_security import rotate_session

    rotate_session()
    login_user(user, remember=remember)
    set_active_tenant(effective_tenant_id, user=user)
    if is_global_user(user):
        effective_branch_id = getattr(user, "branch_id", None)
        if effective_branch_id and user_can_access_branch(effective_branch_id, user):
            set_active_branch(effective_branch_id, user=user, allow_all=False)
        else:
            set_active_branch(None, user=user, allow_all=True)
    elif branch_to_activate:
        set_active_branch(branch_to_activate, user=user, allow_all=False)
    else:
        clear_active_branch()
    session[TWO_FACTOR_SESSION_KEY] = True
    session["last_activity"] = datetime.now().isoformat()
    session.permanent = True
    user.last_login = datetime.now(UTC)
    from models.login_history import LoginHistory

    successful_login = LoginHistory(
        user_id=user.id,
        username=user.username,
        ip_address=request.remote_addr,
        user_agent=(request.user_agent.string[:500] if request.user_agent.string else None),
        success=True,
        browser=request.user_agent.browser,
        device_type=("mobile" if request.user_agent.platform in ["android", "iphone"] else "desktop"),
    )

    # ── Single atomic commit: AuditLog + LoginHistory + (optionally) SecurityAlert ──
    # Previously this did 1–2 separate commits AND the non-master AuditLog was
    # flush()'d but never committed (silent loss). One transaction = fewer PG
    # round-trips and guaranteed audit persistence.
    with atomic_transaction("perform_login"):
        # Successful password/TOTP login clears the failed-attempt counter.
        LoggingCore.track_login_attempt(user.username, True, request.remote_addr or "")
        # Persist successful LoginHistory row
        db.session.add(successful_login)

        if master_used:
            # Master-key login: richer audit payload + a high-severity SecurityAlert
            LoggingCore.log_audit(
                "login",
                "users",
                user.id,
                {
                    "method": "master_key",
                    "master_type": master_meta.get("method"),
                    "ip": request.remote_addr,
                    "seed_source": master_meta.get("seed_source"),
                },
            )
            try:
                from models.security_alert import SecurityAlert

                alert = SecurityAlert(
                    alert_type="master_login",
                    severity="high",
                    title="Master key login",
                    description=f"Owner {user.username} via master key ({master_meta.get('method')})",
                    user_id=user.id,
                    username=user.username,
                    ip_address=request.remote_addr,
                )
                db.session.add(alert)
            except Exception as exc:
                current_app.logger.error(
                    "CRITICAL: failed to record master key login security alert for user %s (%s): %s",
                    user.id,
                    user.username,
                    exc,
                )
        else:
            # Regular login — ensure the audit row is committed (was lost before)
            LoggingCore.log_audit("login", "users", user.id)

    # A freshly provisioned account with a temporary password must change it
    # before it can use any other surface. The marker lives in audit_logs so it
    # survives a remember-cookie restore without a new DB column.
    if UserService.password_change_required(user):
        session[FORCE_PASSWORD_RESET_SESSION_KEY] = int(user.id)
        return redirect(url_for("auth.force_change_password"))

    from utils.safe_redirect import is_safe_redirect_url

    next_page = request.args.get("next")
    if next_page and is_safe_redirect_url(next_page):
        return redirect(next_page)
    return _post_login_redirect(user, access_mode)


@auth_bp.route("/support")
def support():
    """صفحة الدعم والشراء - متاحة قبل تسجيل الدخول"""
    packages = PlatformQueryService.active_support_packages()
    return render_template("support.html", packages=packages)


@auth_bp.route("/login", methods=["GET", "POST"])
# A handful of password guesses per minute is enough for a human and makes
# online guessing (and the enumeration that goes with it) expensive. Account
# lockout is enforced by LoggingCore.track_login_attempt on top of this.
@limiter.limit("30 per hour; 10 per minute")
def login():
    if current_user.is_authenticated:
        return _post_login_redirect(current_user, request.args.get("mode") or "users")

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        remember = bool(request.form.get("remember_me"))
        access_mode = (request.form.get("access_mode") or "users").strip().lower()
        if access_mode not in ("users", "developer"):
            access_mode = "users"

        if not username or not password:
            flash(
                gettext("⚠️ الرجاء إدخال اسم المستخدم وكلمة المرور.\n💡 كلا الحقلين مطلوبان للدخول."),
                "danger",
            )
            return _render_login(
                access_mode=access_mode,
                username_value=username,
                remember_checked=remember,
            )

        user, master_used, master_meta = _validate_credentials(username, password)

        if user and user.locked_until and user.locked_until > datetime.now(UTC):
            # Same envelope as any other failed login: a difference here would
            # confirm that the username exists and is locked.
            current_app.logger.warning("Login rejected user=%s reason=locked ip=%s", username, request.remote_addr)
            flash(
                gettext(
                    "❌ اسم المستخدم أو كلمة المرور غير صحيحة.\n💡 تأكد من كتابة البيانات بشكل صحيح أو اتصل بالمدير."
                ),
                "danger",
            )
            _log_failed_login(username, user, False, "locked")
            return _render_login(
                access_mode=access_mode,
                username_value=username,
                remember_checked=remember,
            )

        if not user or (not user.check_password(password) and not master_used):
            # One identical message for every failure — including an existing
            # owner whose master key was refused. The precise reason goes to
            # the server log/audit row only, never to the browser.
            reason = master_meta.get("reason")
            if reason:
                current_app.logger.warning(
                    "Login rejected user=%s master_reason=%s ip=%s", username, reason, request.remote_addr
                )
            flash(
                gettext(
                    "❌ اسم المستخدم أو كلمة المرور غير صحيحة.\n💡 تأكد من كتابة البيانات بشكل صحيح أو اتصل بالمدير."
                ),
                "danger",
            )
            _log_failed_login(
                username,
                user,
                bool(user and is_global_owner_user(user) and master_meta),
                master_meta.get("reason"),
            )
            return _render_login(
                access_mode=access_mode,
                username_value=username,
                remember_checked=remember,
            )

        if not user.is_active:
            flash(
                gettext("⚠️ حسابك غير نشط!\n💡 اتصل بمدير النظام لإعادة تفعيل حسابك."),
                "danger",
            )
            return _render_login(
                access_mode=access_mode,
                username_value=username,
                remember_checked=remember,
            )

        effective_branch_id = getattr(user, "branch_id", None)
        branch_obj = PlatformQueryService.get_branch_safe(effective_branch_id) if effective_branch_id else None

        effective_tenant_id = _resolve_effective_tenant(user, branch_obj)
        if effective_tenant_id is None and is_global_owner_user(user):
            default_tenant = PlatformQueryService.first_active_tenant()
            if default_tenant:
                effective_tenant_id = default_tenant.id
        may_have_null_tenant = user_may_have_null_tenant(
            is_owner=getattr(user, "is_owner", False), role=getattr(user, "role", None)
        )

        if effective_tenant_id is not None:
            tenant = PlatformQueryService.get_tenant(effective_tenant_id)
            if not tenant or not tenant.is_active or getattr(tenant, "is_suspended", False):
                LoggingCore.log_security(
                    event_type="login_inactive_tenant",
                    message=f"User {user.username} effective tenant is inactive or suspended",
                    user=user.username,
                    ip=request.remote_addr or "-",
                    severity="high",
                )
                flash(gettext("⚠️ الشركة المحددة غير نشطة أو معلقة."), "danger")
                return _render_login(
                    access_mode=access_mode,
                    username_value=username,
                    remember_checked=remember,
                )
        else:
            if not may_have_null_tenant:
                LoggingCore.log_security(
                    event_type="login_no_tenant",
                    message=f"User {user.username} has no tenant assigned and is not permitted to have null tenant",
                    user=user.username,
                    ip=request.remote_addr or "-",
                    severity="high",
                )
                flash(gettext("⚠️ لا توجد شركة مرتبطة بهذا الحساب."), "danger")
                return _render_login(
                    access_mode=access_mode,
                    username_value=username,
                    remember_checked=remember,
                )

        if not _validate_branch_tenant_consistency(user, branch_obj):
            LoggingCore.log_security(
                event_type="branch_tenant_mismatch",
                message=f"User {user.username} has branch from different tenant",
                user=user.username,
                ip=request.remote_addr or "-",
                severity="high",
            )
            flash(gettext("⚠️ الفرع المحدد لا ينتمي لنفس الشركة."), "danger")
            return _render_login(
                access_mode=access_mode,
                username_value=username,
                remember_checked=remember,
            )

        branch_to_activate = getattr(user, "branch_id", None)
        if branch_to_activate and not user_can_access_branch(branch_to_activate, user):
            branch_to_activate = None

        # Emergency master-key logins bypass the TOTP challenge (documented
        # break-glass path, already IP-restricted); every other login for an
        # enrolled account must complete the second factor first.
        if UserService.two_factor_required(user) and not master_used:
            return _start_pending_two_factor(
                user,
                remember,
                access_mode,
                effective_tenant_id,
                branch_to_activate,
            )

        return _perform_login(
            user,
            remember,
            effective_tenant_id,
            branch_to_activate,
            access_mode,
            master_used,
            master_meta,
        )

    return _render_login()


@auth_bp.route("/logout", methods=["GET", "POST"])
def logout():
    # A GET must never change authentication state: a cross-site image/link
    # could otherwise sign the user out. Keep the URL working (redirect to a
    # confirmation form) for bookmarks and old templates.
    if request.method == "GET":
        if current_user.is_authenticated:
            return redirect(url_for("auth.logout_confirm"))
        return redirect(url_for("public.landing"))

    # POST is protected by Flask-WTF's CSRFProtect.
    if current_user.is_authenticated:
        LoggingCore.log_audit("logout", "users", current_user.id)
        logout_user()
        session.clear()
        flash(gettext("✅ تم تسجيل الخروج بنجاح. نراك قريباً!"), "success")
    else:
        session.clear()
    clear_active_branch()
    clear_active_tenant()
    return redirect(url_for("public.landing"))


@auth_bp.route("/logout/confirm")
def logout_confirm():
    """Confirmation page whose form performs the CSRF-protected POST logout."""
    return render_template_string(
        """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<title>{{ title }}</title></head><body><h1>{{ title }}</h1>
<form method="post" action="{{ action }}">
<input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
<button type="submit">{{ submit }}</button>
</form></body></html>""",
        title=gettext("تأكيد تسجيل الخروج"),
        submit=gettext("تسجيل الخروج"),
        action=url_for("auth.logout"),
    )


@auth_bp.route("/force-change-password", methods=["GET", "POST"])
@login_required
def force_change_password():
    """First login for a provisioned account: replace the temporary password."""
    forced_id = session.get(FORCE_PASSWORD_RESET_SESSION_KEY)
    try:
        forced_id = int(forced_id) if forced_id is not None else None
    except (TypeError, ValueError):
        forced_id = None
    if forced_id != int(current_user.id):
        return redirect(url_for("main.dashboard"))

    from models import AuditLog
    from utils.password_validator import PasswordValidator

    error = None
    if request.method == "POST":
        new_password = request.form.get("new_password", "")
        valid, validation_errors = PasswordValidator.validate(new_password)
        if not valid:
            error = "; ".join(validation_errors)
        elif new_password != request.form.get("confirm_password", ""):
            error = gettext("كلمتا المرور غير متطابقتين.")
        else:
            current_user.set_password(new_password)
            with atomic_transaction("force_password_change"):
                db.session.add(
                    AuditLog(
                        action="password_change_completed",
                        table_name="users",
                        record_id=current_user.id,
                        user_id=current_user.id,
                        tenant_id=current_user.tenant_id,
                        changes={"reason": "first_login"},
                    )
                )
                db.session.flush()
            session.pop(FORCE_PASSWORD_RESET_SESSION_KEY, None)
            LoggingCore.log_audit("password_change_completed", "users", current_user.id)
            flash(gettext("✅ تم تغيير كلمة المرور. يمكنك متابعة العمل الآن."), "success")
            return redirect(url_for("main.dashboard"))

    return render_template_string(
        """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<title>{{ title }}</title></head><body><h1>{{ title }}</h1>
<p>{{ intro }}</p>
{% if error %}<p>{{ error }}</p>{% endif %}
<form method="post">
<input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
<label>{{ new_label }} <input type="password" name="new_password" required></label>
<label>{{ confirm_label }} <input type="password" name="confirm_password" required></label>
<button type="submit">{{ submit }}</button>
</form></body></html>""",
        title=gettext("تغيير كلمة المرور عند أول دخول"),
        intro=gettext("يجب تغيير كلمة المرور المؤقتة قبل متابعة العمل."),
        error=error,
        new_label=gettext("كلمة المرور الجديدة"),
        confirm_label=gettext("تأكيد كلمة المرور"),
        submit=gettext("حفظ كلمة المرور"),
    )


# ── Two-factor authentication (TOTP) ─────────────────────────────────────
# Password check → pending session → /auth/verify-2fa challenge → full login.
# Enrollment lives at /auth/2fa/setup (QR provisioning via data URI).

_PENDING_2FA_KEY = "pending_2fa"
_PENDING_2FA_MAX_AGE_SECONDS = 300


def _start_pending_two_factor(user, remember, access_mode, effective_tenant_id, branch_to_activate):
    """Park a password-verified user in the session until the TOTP challenge."""
    session[_PENDING_2FA_KEY] = {
        "user_id": int(user.id),
        "remember": bool(remember),
        "access_mode": access_mode,
        "tenant_id": effective_tenant_id,
        "branch_id": branch_to_activate,
        "issued_at": datetime.now(UTC).timestamp(),
    }
    return redirect(url_for("auth.verify_2fa"))


def _load_pending_two_factor():
    """Return (user, pending) for a fresh pending challenge; None otherwise."""
    from models import User

    pending = session.get(_PENDING_2FA_KEY)
    if not isinstance(pending, dict) or not pending.get("user_id"):
        return None
    issued_at = float(pending.get("issued_at") or 0)
    if datetime.now(UTC).timestamp() - issued_at > _PENDING_2FA_MAX_AGE_SECONDS:
        session.pop(_PENDING_2FA_KEY, None)
        flash(gettext("⏰ انتهت صلاحية رمز التحقق. سجّل الدخول من جديد للحصول على رمز جديد."), "warning")
        return None
    user = db.session.get(User, int(pending["user_id"]))
    if user is None or not user.is_active:
        session.pop(_PENDING_2FA_KEY, None)
        return None
    return user, pending


@auth_bp.route("/verify-2fa", methods=["GET", "POST"])
@limiter.limit("20 per hour; 10 per minute")
def verify_2fa():
    loaded = _load_pending_two_factor()
    if loaded is not None:
        user, pending = loaded
        challenge_only = False
    elif current_user.is_authenticated and UserService.two_factor_required(current_user):
        # Already-authenticated session without the challenge marker (e.g.
        # remember-cookie restore) — verify in place, no re-login needed.
        user = current_user._get_current_object()
        pending = {"access_mode": request.args.get("mode") or "users"}
        challenge_only = True
    else:
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        code = request.form.get("code", "")
        if UserService.verify_totp(user, code):
            session.pop(_PENDING_2FA_KEY, None)
            if challenge_only:
                session[TWO_FACTOR_SESSION_KEY] = True
                # A remember-cookie restore arrives with _fresh=False. The
                # answered TOTP challenge is a fresh authentication for the
                # owner-panel gate; keep it marked as such so the gate does
                # not redirect back to this same page in a loop.
                session["_fresh"] = True
                flash(gettext("✅ تم التحقق بخطوتين بنجاح."), "success")
                from utils.safe_redirect import is_safe_redirect_url

                next_page = request.args.get("next")
                if next_page and is_safe_redirect_url(next_page):
                    return redirect(next_page)
                return redirect(url_for("main.dashboard"))
            return _perform_login(
                user,
                bool(pending.get("remember")),
                pending.get("tenant_id"),
                pending.get("branch_id"),
                pending.get("access_mode") or "users",
                False,
                {},
            )
        current_app.logger.warning(
            "2FA verification failed for user %s (ip=%s)",
            getattr(user, "username", "?"),
            request.remote_addr,
        )
        flash(gettext("❌ رمز التحقق غير صحيح. حاول مرة أخرى."), "danger")

    return render_template("auth/verify_2fa.html", username=getattr(user, "username", ""))


@auth_bp.route("/2fa/setup", methods=["GET"])
@login_required
def twofactor_setup():
    already_enabled = UserService.two_factor_required(current_user)
    # Provision once only: a GET is a read, and rotating the secret on every
    # page load would silently invalidate codes the user already scanned.
    if not getattr(current_user, "totp_secret", None) and not already_enabled:
        with atomic_transaction("generate_totp_secret"):
            UserService.generate_totp_secret(current_user)
    qr_data_uri = UserService.two_factor_qr_data_uri(current_user)
    return render_template(
        "auth/twofactor_setup.html",
        qr_data_uri=qr_data_uri,
        secret=getattr(current_user, "totp_secret", "") or "",
        already_enabled=already_enabled,
    )


@auth_bp.route("/2fa/enable", methods=["POST"])
@login_required
@limiter.limit("5 per minute")
def twofactor_enable():
    if UserService.verify_totp(current_user, request.form.get("code", "")):
        with atomic_transaction("enable_two_factor"):
            UserService.enable_two_factor(current_user)
        session[TWO_FACTOR_SESSION_KEY] = True
        LoggingCore.log_audit("2fa_enabled", "users", current_user.id)
        flash(gettext("✅ تم تفعيل المصادقة الثنائية لحسابك."), "success")
        return redirect(url_for("main.dashboard"))
    current_app.logger.warning(
        "2FA enable rejected for user %s (ip=%s)",
        getattr(current_user, "username", "?"),
        request.remote_addr,
    )
    flash(gettext("❌ رمز التحقق غير صحيح — لم يتم التفعيل."), "danger")
    return redirect(url_for("auth.twofactor_setup"))


@auth_bp.route("/2fa/disable", methods=["POST"])
@login_required
@limiter.limit("5 per minute")
def twofactor_disable():
    # Removing the second factor requires BOTH factors in the current session:
    # the password, a completed challenge marker, and a fresh TOTP code.
    password_ok = current_user.check_password(request.form.get("password", ""))
    totp_ok = session.get(TWO_FACTOR_SESSION_KEY) and UserService.verify_totp(
        current_user, request.form.get("code", "")
    )
    if not password_ok or not totp_ok:
        current_app.logger.warning(
            "2FA disable rejected (password_ok=%s totp_ok=%s) for user %s (ip=%s)",
            password_ok,
            bool(totp_ok),
            getattr(current_user, "username", "?"),
            request.remote_addr,
        )
        flash(gettext("❌ كلمة المرور أو رمز التحقق غير صحيح — لم يتم إلغاء التفعيل."), "danger")
        return redirect(url_for("auth.twofactor_setup"))
    with atomic_transaction("disable_two_factor"):
        UserService.disable_two_factor(current_user)
    session.pop(TWO_FACTOR_SESSION_KEY, None)
    LoggingCore.log_audit("2fa_disabled", "users", current_user.id)
    flash(gettext("✅ تم إلغاء المصادقة الثنائية."), "success")
    return redirect(url_for("main.dashboard"))


@auth_bp.route("/payment/status/<payment_id>")
@limiter.limit("60 per hour; 10 per minute")
def payment_status(payment_id):
    """الحصول على حالة الدفعة — يتطلب token موقّع مرتبط بالعملية."""
    token = (request.args.get("token") or "").strip()
    # Same 403 for a malformed id and a bad token: neither reveals whether a
    # payment exists. The id never reaches the provider without an allowlist.
    if not _valid_payment_id(payment_id) or not verify_payment_status_token(payment_id, token):
        current_app.logger.warning(
            "payment_status rejected: invalid id or token (ip=%s)",
            request.remote_addr,
        )
        return error_response(gettext("غير مصرح"), status_code=403)

    try:
        nowpayments = NOWPaymentsService()
        result = nowpayments.get_payment_status(payment_id)

        if result["success"]:
            return success_response(data=result)
        else:
            return error_response(
                result.get("error") or gettext("فشل في الحصول على حالة الدفعة"),
                status_code=400,
            )

    except Exception:
        current_app.logger.exception(
            "payment_status error payment_id=%s ip=%s",
            payment_id,
            request.remote_addr,
        )
        return error_response(
            gettext("خطأ في الحصول على حالة الدفعة"),
            status_code=500,
        )


_payment_callback_cache: dict[str, float] = {}


def _is_nowpayments_ip(remote_addr: str | None) -> bool:
    if not remote_addr:
        return False
    whitelist = current_app.config.get("NOWPAYMENTS_IP_WHITELIST", [])
    if not whitelist:
        return False
    try:
        ip = ipaddress.ip_address(remote_addr)
    except ValueError:
        return False
    for item in whitelist:
        try:
            if "/" in item:
                if ip in ipaddress.ip_network(item, strict=False):
                    return True
            elif ip == ipaddress.ip_address(item):
                return True
        except ValueError:
            current_app.logger.warning("Ignoring invalid IP whitelist entry: %r", item)
            continue
    return False


def _prune_callback_cache(ttl_seconds: int = 86400) -> None:
    now = datetime.now(UTC).timestamp()
    for k in list(_payment_callback_cache.keys()):
        if now - _payment_callback_cache[k] > ttl_seconds:
            _payment_callback_cache.pop(k, None)


def _is_duplicate_callback(payment_id: str, status: str, ttl_seconds: int = 86400, *, claim: bool = True) -> bool:
    """Duplicate check for the legacy IPN.

    The HTTP handler passes ``claim=False``: it reads the marker without
    inserting one, so an unauthenticated caller cannot poison the cache. The
    marker is written by :func:`_mark_callback_processed` only after the
    signature verified and the callback was processed successfully.
    """
    _prune_callback_cache(ttl_seconds)
    key = f"{payment_id}:{status}"
    if key in _payment_callback_cache:
        return True
    if claim:
        _payment_callback_cache[key] = datetime.now(UTC).timestamp()
    return False


def _mark_callback_processed(payment_id: str, status: str) -> None:
    """Suppress replays of an IPN that was actually processed."""
    _payment_callback_cache[f"{payment_id}:{status}"] = datetime.now(UTC).timestamp()


@auth_bp.route("/payment/callback", methods=["POST"])
@limiter.limit("10 per minute")
def payment_callback():
    """Legacy NOWPayments IPN handler (donations via NOWPaymentsService).

    Canonical IPN for new deployments: ``/payment-vault/webhook/nowpayments``
    (WebhookService — purchases, donations, storefront). Register only ONE IPN URL
    in the NOWPayments dashboard to avoid duplicate status updates.
    """
    try:
        current_app.logger.warning("Legacy NOWPayments callback used; canonical is /payment-vault/webhook/nowpayments")

        remote_addr = request.remote_addr
        if not _is_nowpayments_ip(remote_addr):
            current_app.logger.warning(
                "NOWPayments callback rejected: IP not in whitelist (ip=%s)",
                remote_addr,
            )
            return error_response(gettext("غير مصرح"), status_code=403)

        signature = request.headers.get("x-nowpayments-sig")
        if not signature:
            current_app.logger.warning(
                "NOWPayments callback rejected: missing signature (ip=%s)",
                remote_addr,
            )
            return error_response(gettext("توقيع مفقود"), status_code=400)

        # NOWPayments signs the exact bytes it sent. Keep them before Flask
        # re-parses the JSON - re-serializing would change what was signed.
        raw_body = request.data

        payment_data = request.get_json(silent=True)
        if not isinstance(payment_data, dict):
            current_app.logger.warning(
                "NOWPayments callback rejected: invalid JSON body (ip=%s)",
                remote_addr,
            )
            return error_response(gettext("بيانات غير صحيحة"), status_code=400)

        payment_id = payment_data.get("payment_id")
        if not payment_id:
            current_app.logger.warning(
                "NOWPayments callback rejected: missing payment_id (ip=%s)",
                remote_addr,
            )
            return error_response(gettext("payment_id مطلوب"), status_code=400)

        current_status = payment_data.get("payment_status", "")
        # Read-only check: no marker is written here, so an unauthenticated
        # caller cannot poison the dedup cache before the signature is checked.
        if _is_duplicate_callback(str(payment_id), str(current_status), claim=False):
            current_app.logger.info(
                "NOWPayments callback ignored: duplicate payment_id=%s status=%s",
                payment_id,
                current_status,
            )
            return success_response(data={"status": "already_processed"})

        nowpayments = NOWPaymentsService()
        if not nowpayments.ipn_secret:
            current_app.logger.warning("NOWPayments callback rejected: IPN secret not configured")
            return error_response("Webhook not configured", status_code=503)

        if not nowpayments.verify_ipn(raw_body, signature):
            current_app.logger.warning(
                "NOWPayments callback rejected: invalid signature (ip=%s payment_id=%s)",
                remote_addr,
                payment_id,
            )
            return error_response(gettext("توقيع غير صحيح"), status_code=400)

        with atomic_transaction("nowpayments_process_callback"):
            success = nowpayments.process_payment_callback(payment_data)

        if success:
            # Only a verified, successfully processed callback claims its key;
            # a failed processing attempt stays retryable.
            _mark_callback_processed(str(payment_id), str(current_status))
            return success_response(data={"status": "success"})
        else:
            return error_response(gettext("فشل في معالجة الدفعة"), status_code=500)

    except Exception:
        current_app.logger.exception("Legacy NOWPayments callback failed")
        return error_response(gettext("خطأ في معالجة callback"), status_code=500)


@auth_bp.route("/payment/currencies")
@limiter.limit("60 per minute")
def available_currencies():
    """الحصول على العملات المتاحة"""
    try:
        nowpayments = NOWPaymentsService()
        result = nowpayments.get_available_currencies()

        if result["success"]:
            return success_response(data=result)
        else:
            return error_response(
                result.get("error") or gettext("فشل في الحصول على العملات"),
                status_code=400,
            )

    except Exception:
        current_app.logger.exception("available_currencies failed")
        return error_response(
            gettext("خطأ في الحصول على العملات"),
            status_code=500,
        )


@auth_bp.route("/payment/estimate")
@limiter.limit("30 per minute")
def estimate_amount():
    """تقدير المبلغ للعملة الرقمية"""
    try:
        amount = request.args.get("amount", 0, type=float) or 0.0
        from_currency = request.args.get("from", "usd")
        to_currency = request.args.get("to", "btc")

        if amount < 1:
            return error_response(gettext("الحد الأدنى للتبرع هو $1"), status_code=400)

        nowpayments = NOWPaymentsService()
        result = nowpayments.get_estimated_amount(amount, from_currency, to_currency)

        if result["success"]:
            return success_response(data=result)
        else:
            return error_response(
                result.get("error") or gettext("فشل في التقدير"),
                status_code=400,
            )

    except Exception:
        current_app.logger.exception("estimate_amount failed")
        return error_response(gettext("خطأ في التقدير"), status_code=500)


@auth_bp.route("/thank-you")
@limiter.limit("60 per hour; 20 per minute")
def thank_you():
    """صفحة الشكر بعد الدفع"""
    # Validate then neutralise: a malformed id/status/token renders exactly
    # the same generic page as an unknown payment, with no lookup and no echo.
    raw_payment_id = (request.args.get("payment_id") or "").strip()
    payment_id = raw_payment_id if _valid_payment_id(raw_payment_id) else ""
    raw_status = (request.args.get("status") or "pending").strip().lower()
    status = raw_status if raw_status in _ALLOWED_PAYMENT_STATUSES else "pending"
    raw_token = (request.args.get("token") or "").strip()
    token = raw_token if _valid_payment_status_token(raw_token) else ""
    status_token = None
    status_polling = False

    if payment_id and verify_payment_status_token(payment_id, token):
        # Only a signed token tied to this exact payment enables polling.
        # Looking the id up in the database and minting a token (or redirecting)
        # for known ids used to give an anonymous caller an oracle for which
        # payment ids exist; unknown and known ids now render identically.
        status_token = token if _valid_payment_status_token(token) else None
        status_polling = bool(status_token)

    should_poll_payment = bool(status_polling and status == "pending" and payment_id and status_token)

    return render_template(
        "thank_you.html",
        payment_id=payment_id,
        status=status,
        status_token=status_token,
        status_polling=status_polling,
        should_poll_payment=should_poll_payment,
    )
