"""
Tenant isolation — each company (tenant) is fully separated.
Company users (including super_admin) cannot access another tenant's data.
Only platform owners (is_owner) may switch tenants via session.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager

from flask import abort, g, has_request_context, session
from flask_login import current_user

from extensions import db
from utils.logger import log_security

logger = logging.getLogger(__name__)

ACTIVE_TENANT_SESSION_KEY = "active_tenant_id"


def _resolve_user(user=None):
    if user is not None:
        return user
    try:
        candidate = current_user._get_current_object()
    except RuntimeError:
        return None
    return candidate if getattr(candidate, "is_authenticated", False) else None


def is_platform_owner(user=None) -> bool:
    """Platform operator (Azad) — may switch active tenant.

    Delegates to the single ownership predicate so a tenant-scoped
    ``is_owner`` user can never become a platform owner here while the route
    guards correctly refuse them.
    """
    from utils.auth_helpers import is_global_owner_user

    return is_global_owner_user(_resolve_user(user))


def is_global_tenant_user(user=None) -> bool:
    """Only platform owner can change active tenant context."""
    return is_platform_owner(user)


def _current_request_id():
    """Identity of the request in flight, or None when there is not one.

    Unwraps the ``request`` proxy to the object it is bound to. If the proxy is
    unbound, or bound to something that is not a request (a stale context-local
    left behind by a finished request), this returns None so callers treat a
    stamped value as stale.
    """
    try:
        from flask import request

        target = request._get_current_object()
    except Exception:
        return None
    if target is None or not hasattr(target, "environ"):
        return None
    return id(target)


def g_active_tenant_is_current():
    """True only when ``g.active_tenant_id`` was stamped for the request in flight.

    ``has_request_context()`` is not a substitute. ``g`` is scoped to the app
    context and an app context outlives a single request whenever something holds
    one open - a test fixture wrapping its work in ``with app.app_context()``, a
    CLI command, a background job - and Flask reuses an already-pushed app
    context rather than pushing a new one. The finished request's tenant then
    stays readable, and ``has_request_context()`` keeps reporting True because
    the context-local that ``g`` belongs to has not been unwound.

    The factory stamps ``g.active_tenant_request`` alongside the tenant id, so
    comparing identities is what actually establishes that the value belongs to
    the request being served now.

    Three cases, not two:

    - a stamp matching the current request: authoritative.
    - **no stamp at all**: active_tenant_id was assigned directly on g inside a
      live request - by a test, by a management command, or by code that resolves
      the tenant itself. g is request-scoped, so such a value belongs to the
      request in flight and is trusted.
    - a stamp that is present but does not match: the value was left behind by a
      finished request. This is the case that has to be rejected, because it is
      how a previous request's tenant got enforced against an unrelated write.

    Treating "no stamp" as untrusted, which an earlier version did, made
    get_active_tenant_id return None for any caller that set g.active_tenant_id
    by hand. The value is still perfectly good; only the pairing was missing. The
    cost was that resolve_tenant_id fell through to counting active tenants and
    raised "3 active tenants found" in tests that never had three tenants - the
    tenant guard working correctly on a context the caller had already answered.
    """
    try:
        from flask import g

        stamped = getattr(g, "active_tenant_request", None)
        if stamped is None:
            return True
        current = _current_request_id()
        return current is not None and stamped == current
    except Exception:
        return False


def get_active_tenant_id(user=None) -> int | None:
    """
    Resolve tenant for the current request.
    Company users are locked to user.tenant_id (session cannot override).
    """
    user = _resolve_user(user)
    if not user or not getattr(user, "is_authenticated", False):
        # Fall back to the per-request tenant set by the factory's
        # before_request (g.active_tenant_id). This is the authoritative value
        # for the whole request and avoids resolving current_user again at
        # query-execution time (which can otherwise yield None and silently
        # empty every tenant-scoped list).
        #
        # Only honoured when that value belongs to the request being served -
        # see g_active_tenant_is_current(). Trusting it merely because a request
        # context is visible would re-enforce a previous request's tenant.
        try:
            if g_active_tenant_is_current():
                from flask import g

                g_tid = getattr(g, "active_tenant_id", None)
                if g_tid is not None:
                    return int(g_tid)
        except Exception:
            logger.debug("Failed to resolve active tenant from g context", exc_info=True)
        return None

    if not is_platform_owner(user):
        tid = user.tenant_id if user is not None else None
        return int(tid or 0) if tid else None

    if g_active_tenant_is_current():
        try:
            raw = session.get(ACTIVE_TENANT_SESSION_KEY)
        except Exception:
            raw = None
        if raw is not None and raw != "":
            try:
                return int(raw)
            except (TypeError, ValueError):
                logger.debug("Ignoring non-numeric active tenant session value: %r", raw)

    tid2 = user.tenant_id if user is not None else None
    return int(tid2 or 0) if tid2 else None


def require_active_tenant_id(user=None) -> int:
    tid = get_active_tenant_id(user)
    if tid is None:
        abort(403, description="لا توجد شركة نشطة مرتبطة بهذا الحساب.")
    return int(tid)


def model_has_tenant(model) -> bool:
    return hasattr(model, "tenant_id")


def apply_tenant_scope(query, model, user=None):
    """Filter query to the active tenant. Empty result if owner has no tenant selected."""
    tid = get_active_tenant_id(user)
    if tid is not None and model_has_tenant(model):
        return query.filter(model.tenant_id == tid)
    if is_platform_owner(user) and model_has_tenant(model):
        return query.filter(model.tenant_id < 0)
    return query


def tenant_query(model, user=None):
    return apply_tenant_scope(model.query, model, user)


def assert_tenant_record(record, *, user=None, or_404: bool = True) -> bool:
    if record is None:
        if or_404:
            abort(404)
        return False

    tid = get_active_tenant_id(user)
    rec_tid = record.tenant_id if record is not None else None

    if rec_tid is None:
        if is_platform_owner(user):
            return True
        if or_404:
            abort(404)
        return False

    if tid is None:
        if or_404:
            abort(403 if is_platform_owner(user) else 404)
        return False

    if int(rec_tid or 0) != int(tid or 0):
        log_security(
            "Cross-tenant record access blocked",
            tenant_id=int(tid or 0),
            event="cross_tenant_attempt",
            record_type=type(record).__name__,
            record_id=getattr(record, "id", None),
            record_tenant_id=int(rec_tid or 0),
        )
        if or_404:
            abort(404)
        return False
    return True


def tenant_get(model, pk, *, user=None, or_404: bool = True):
    obj = db.session.get(model, int(pk))
    if obj is None:
        if or_404:
            abort(404)
        return None
    assert_tenant_record(obj, user=user, or_404=or_404)
    return obj


def tenant_get_or_404(model, pk, user=None):
    return tenant_get(model, pk, user=user, or_404=True)


def assign_tenant_id(record, user=None):
    if record.tenant_id if record is not None else None:
        return record
    record.tenant_id = require_active_tenant_id(user)
    return record


def scoped_user_query(user=None, *, active_only: bool = False, exclude_owners: bool = False):
    """User queries with tenant isolation (User is exempt from ORM auto-scoping)."""
    from models.user import User

    user = _resolve_user(user)
    query = User.query
    if exclude_owners:
        query = query.filter(User.is_owner.is_(False))
    if active_only:
        query = query.filter(User.is_active)

    tid = get_active_tenant_id(user)
    if tid is not None:
        return query.filter(User.tenant_id == tid)
    if is_platform_owner(user):
        return query
    return query.filter(User.tenant_id < 0)


def require_report_tenant_id(user=None) -> int:
    """Reports require an active tenant — blocks cross-tenant views for platform owner without selection."""
    return require_active_tenant_id(user)


def set_active_tenant(tenant_id, user=None):
    from models.tenant import Tenant

    if tenant_id is None or tenant_id == "":
        session.pop(ACTIVE_TENANT_SESSION_KEY, None)
        return

    user = _resolve_user(user)

    # Validate tenant_id is integer
    try:
        tenant_id = int(tenant_id)
    except (TypeError, ValueError):
        raise ValueError("Invalid tenant ID")

    # If not authenticated, reject non-empty tenant_id
    if not user or not getattr(user, "is_authenticated", False):
        raise ValueError("Unauthenticated users cannot set tenant_id")

    from utils.auth_helpers import is_platform_role_slug

    slug = getattr(getattr(user, "role", None), "slug", None)
    own_tenant_id = getattr(user, "tenant_id", None)
    # A developer/owner/super_admin role that has been attached to a tenant is
    # a tenant user, not a platform operator. It must never use the owner's
    # tenant-switch privilege simply because of its slug.
    tenant_bound_platform_role = is_platform_role_slug(slug) and own_tenant_id is not None

    # Platform owner (tenantless) may set any active tenant; everyone else —
    # including a tenant-bound platform-ish role — is locked to their tenant.
    platform_owner = is_platform_owner(user) and not tenant_bound_platform_role
    if platform_owner:
        pass  # Allow platform owner to set any tenant
    else:
        # Normal user may only set their own user.tenant_id
        user_tenant_id = own_tenant_id
        if user_tenant_id is None:
            raise ValueError("Normal users must have a tenant_id")
        try:
            user_tenant_id = int(user_tenant_id or 0)
        except (TypeError, ValueError):
            raise ValueError("Normal users must have a valid integer tenant_id")
        if tenant_id != user_tenant_id:
            log_security(
                "Cross-tenant switch attempt blocked",
                tenant_id=user_tenant_id,
                event="cross_tenant_attempt",
                attempted_tenant_id=tenant_id,
                user_id=getattr(user, "id", None),
                platform_role_slug=slug if tenant_bound_platform_role else None,
            )
            if tenant_bound_platform_role:
                raise ValueError("Tenant-bound platform roles cannot switch tenants")
            raise ValueError("Normal users can only set their own tenant_id")

    # Validate tenant exists and is active
    tenant = db.session.get(Tenant, tenant_id)
    if not tenant:
        raise ValueError("Tenant not found")

    if not tenant.is_active or getattr(tenant, "is_suspended", False):
        raise ValueError("Tenant is not active or is suspended")

    session[ACTIVE_TENANT_SESSION_KEY] = tenant_id


def clear_active_tenant():
    session.pop(ACTIVE_TENANT_SESSION_KEY, None)


@contextmanager
def without_tenant_scope():
    """Disable automatic ORM tenant filters (system init, migrations, cross-tenant admin tools)."""
    prev = getattr(g, "skip_tenant_scope", False) if has_request_context() else False
    if has_request_context():
        g.skip_tenant_scope = True
    try:
        yield
    finally:
        if has_request_context():
            g.skip_tenant_scope = prev


def get_tenant_status(tenant_id: int | None) -> dict:
    """Return tenant status dict; used by middleware and public pages."""
    from models.tenant import Tenant

    if tenant_id is None:
        return {"ok": True, "suspended": False, "reason": None}

    tenant = db.session.get(Tenant, int(tenant_id))
    if tenant is None:
        return {
            "ok": False,
            "suspended": True,
            "reason": "Tenant not found",
            "tenant": None,
        }

    if not tenant.is_active or getattr(tenant, "is_suspended", False):
        return {
            "ok": False,
            "suspended": True,
            "reason": tenant.suspension_reason or "Tenant suspended",
            "tenant": tenant,
        }
    return {"ok": True, "suspended": False, "reason": None, "tenant": tenant}
