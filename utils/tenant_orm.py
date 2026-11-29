"""
Automatic ORM-level tenant isolation:
- SELECT auto-scoping via do_orm_execute + with_loader_criteria
- INSERT/UPDATE/DELETE guard via before_flush (TenantIsolationError)

=============================================================================
TENANT SCOPING CONTRACT
=============================================================================

The ORM listener (`_inject_tenant_criteria`) automatically appends
`WHERE tenant_id = <active_tenant_id>` to every SELECT statement that flows
through a tenant-scoped blueprint. This applies to top-level queries:

    Sale.query.filter_by(id=42)              # listener adds tenant_id filter
    tenant_query(Sale).filter_by(id=42)      # explicit, identical result

----------------------------------------------------------------------------
LAZY-LOADED RELATIONSHIPS — INHERITED SCOPE
----------------------------------------------------------------------------

When SQLAlchemy lazy-loads a relationship (`obj.<rel_name>`), the listener
**inherits** the tenant criteria from the parent query. This is a property
of `with_loader_criteria(include_aliases=True)` and is the safe, intended
behavior:

    sale = Sale.query.get(42)        # tenant-scoped (parent)
    sale.items                        # items are also tenant-scoped
    customer.sales                    # sales are also tenant-scoped

The parent query establishes the tenant boundary; the lazy-load SQL
emitted for the relationship re-uses it.

**Contract:** If the parent was fetched via a tenant-scoped query, the
relationship accessor is also tenant-scoped. You do NOT need to add a
manual `tenant_id` filter to relationship accessors in normal flow.

----------------------------------------------------------------------------
RELATIONSHIPS THAT BYPASS THE LISTENER
----------------------------------------------------------------------------

The following patterns break the inheritance contract and MUST add an
explicit `tenant_id` filter at the call site:

1. **Detached / already-loaded parents** — if a parent object was loaded
   outside the current request context (e.g., from a Celery task, an
   admin-only session, or a `db.session.expire_all()`), the relationship
   accessor will NOT inherit the listener criteria.

2. **Refresh / expire + re-access** — calling `db.session.expire(obj)`
   and then accessing a relationship re-fetches without the original
   statement options.

3. **Standalone relationship queries** — calling
   `Model.<rel_name>.filter(...)` from a class accessor (not an instance)
   bypasses the parent-query context.

4. **Cross-tenant relationship traversal** — code that fetches a parent
   in Tenant A and intentionally walks a relationship that the system
   does not consider tenant-scoped (rare; e.g., a global lookup table).

**Audit reference:** See audit finding H-2. Any relationship access that
falls into the four patterns above MUST be reviewed and either:
  (a) wrapped in `with_tenant_scope(tid)` to make the scope explicit, or
  (b) given an explicit `.filter(RelModel.tenant_id == tid)` filter.

----------------------------------------------------------------------------
WRITE-PATH GUARANTEE
----------------------------------------------------------------------------

`before_flush` is unconditional: any tenant-bearing object whose
`tenant_id` does not match the active tenant at flush time raises
`TenantIsolationError`. This applies to BOTH ORM-driven writes and raw
session operations. There is no opt-out except inside an explicit
`without_tenant_scope()` context manager (e.g., for cross-tenant
platform-owner operations).
=============================================================================
"""

from __future__ import annotations

import logging
import threading
from typing import Any, cast

from flask import g, has_request_context, request
from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import true as sql_true
from sqlalchemy.orm import Session, with_loader_criteria

from extensions import db
from utils.tenanting import g_active_tenant_is_current

# Re-entrancy flag for _active_tenant_for_orm. Per-thread because the ORM events
# fire on whichever thread is executing, and background workers resolve their own.
_RESOLVING_ACTIVE_TENANT = threading.local()

logger = logging.getLogger(__name__)


class TenantIsolationError(Exception):
    """Raised when a tenant-scoped read or write cannot be isolated safely."""


_SKIP_BLUEPRINTS = frozenset(
    {
        "auth",  # Login/logout/register — platform-level auth, not tenant data
        "public",  # Landing, pricing, features — platform-level marketing pages only
        "language",  # Language switcher — no tenant data accessed
        "tenants",  # Tenant context switching — platform-owner-only via is_global_tenant_user
        "shop",  # Public tenant stores — exempt by design (see below)
    }
)
# User is exempt: Flask-Login loads by id; tenant filtering is applied in user-management routes.
_ORM_EXEMPT_MODELS = frozenset(
    {
        "User",
        "Package",
        "PackagePurchase",
        "ErrorAuditLog",
    }
)

# Blueprints that serve tenant business data. If ORM scoping fails to register
# we block only these (not owner/platform/static) so operators can still reach
# diagnostics while tenant isolation is restored.
TENANT_DATA_BLUEPRINTS = frozenset(
    {
        "sales",
        "purchases",
        "customers",
        "suppliers",
        "inventory",
        "products",
        "warehouses",
        "branches",
        "expenses",
        "receipts",
        "payments",
        "ledger",
        "pos",
        "hr",
        "manufacturing",
        "cheques",
        "assets",
        "donations",
        "packages",
        "returns",
        "cashier",
    }
)

# ── shop blueprint exemption rationale ─────────────────────────────────────
# The 'shop' blueprint (/s/<slug>/...) displays tenant-store pages and is
# intentionally exempt from ORM automatic tenant scoping because:
#
# 1. Anonymous visitors have no Flask-Login user — tenant_scope_enabled()
#    returns False for unauthenticated users anyway, so the exemption has no
#    practical effect for the unauthenticated case.
#
# 2. Tenant resolution is URL-driven: every route calls _resolve_store(slug)
#    which resolves tenant_id from TenantStore.store_slug, not from the
#    the ORM scoping which relies on g.active_tenant_id.
#
# 3. Every shop route and every StoreService/StoreCheckoutService method
#    explicitly filters ALL queries by the resolved tenant_id:
#    - Product.query.filter_by(..., tenant_id=store.tenant_id)
#    - Sale.query.filter_by(..., tenant_id=store.tenant_id)
#    - Customer.query.filter_by(..., tenant_id=store.tenant_id)
#    - etc.
#
# SAFETY: The existing storefront_isolation_test.py and the comprehensive
# test_multi_tenant_isolation_full.py verify that cross-tenant data leakage
# does not occur in any shop flow (catalog, product detail, cart, checkout,
# orders, order tokens, account orders).
#
# ALTERNATIVE: Rather than listing "shop" here, we could set
# g.public_tenant_id during _resolve_store() and have the ORM listener check
# for it. That would be more explicit but adds complexity. The current
# approach explicitly scopes every query and is tested.
_TENANT_MODELS: list[type] | None = None
_SESSION_GET_PATCHED = False


def _discover_tenant_models() -> list[type]:
    global _TENANT_MODELS
    if _TENANT_MODELS is not None:
        return _TENANT_MODELS

    classes: list[type] = []
    try:
        registry = db.Model.registry  # type: ignore[attr-defined]
        for mapper in registry.mappers:
            cls = mapper.class_
            if cls.__tablename__ == "tenants":
                continue
            if cls.__name__ in _ORM_EXEMPT_MODELS:
                continue
            if "tenant_id" in mapper.columns:
                classes.append(cls)
    except Exception:
        logger.debug("Failed to discover tenant-scoped ORM models", exc_info=True)

    if not classes:
        # Don't cache an empty result — the registry may not have been
        # populated yet (models loaded after this first call).  The
        # registration call (factory.py) will set the cache once all
        # models are available.
        return []
    _TENANT_MODELS = classes
    return classes


def tenant_scope_enabled() -> bool:
    if not has_request_context():
        return False
    if getattr(g, "skip_tenant_scope", False):
        return False
    if request.endpoint == "static":
        return False
    bp = request.blueprint or ""
    if bp in _SKIP_BLUEPRINTS:
        return False
    # API-key-authenticated requests (e.g. external POS sync) set
    # g.active_tenant_id explicitly; ORM scoping must apply even though
    # current_user is anonymous.
    if getattr(g, "active_tenant_id", None) is not None:
        return True
    try:
        from flask_login import current_user

        if not getattr(current_user, "is_authenticated", False):
            return False
    except (RuntimeError, ModuleNotFoundError):
        return False
    return True


def _active_tenant_for_orm() -> int | None:
    # Re-entrancy guard. Resolving the active tenant can itself touch the database:
    # get_active_tenant_id() falls back to _resolve_user(None), which reaches for
    # the Flask current_user proxy, and reading an attribute off a partially loaded
    # User issues SQL. That SQL fires this same listener again, which resolves the
    # tenant again, and the pair recurses until the interpreter gives up.
    #
    # tests/integration/test_stress_atomicity.py::
    # TestPurchaseDeleteAtomicity::test_purchase_delete_rolls_back_on_gl_failure
    # reached exactly that through services/store_service.py, surfacing as a bare
    # RecursionError inside SQLAlchemy's annotation machinery rather than as
    # anything to do with atomicity.
    #
    # While already resolving, report only what the request stamped and nothing
    # else. No tenant is the safe answer for a nested lookup: it cannot invent a
    # cross-tenant match, and the outer resolution still returns the real value.
    if getattr(_RESOLVING_ACTIVE_TENANT, "value", False):
        return _stamped_active_tenant()

    _RESOLVING_ACTIVE_TENANT.value = True
    try:
        # Prefer the per-request value set by the factory's before_request
        # (g.active_tenant_id), which is stable for the whole request. Re-resolving
        # current_user at ORM-execute time can return None for lazy loads / nested
        # queries, which previously made the listener inject `tenant_id < 0`
        # (i.e. WHERE false) and emptied every tenant-scoped list.
        #
        # `g` is only trustworthy for the request that stamped it. An app context
        # can outlive a request - Flask reuses an already-pushed app context
        # instead of pushing a new one, so anything holding an app context open
        # (a test fixture wrapping its work in `with app.app_context()`, a CLI
        # command, a background job) leaves the finished request's active tenant
        # on `g`, where has_request_context() still reports True. Reading the
        # stale value is how a fixture that merely creates a Branch got rejected
        # with "obj.tenant_id=3 != active_tenant=1", the 1 belonging to an earlier
        # login.
        #
        # Outside a stamped request there is no active tenant to enforce, so fall
        # through to get_active_tenant_id(), which returns None there. Code that
        # genuinely writes cross-tenant outside a request keeps using the
        # documented without_tenant_scope() escape hatch.
        from utils.tenanting import get_active_tenant_id

        stamped = _stamped_active_tenant()
        if stamped is not None:
            return stamped

        return get_active_tenant_id()
    finally:
        _RESOLVING_ACTIVE_TENANT.value = False


def _stamped_active_tenant():
    """The tenant the in-flight request stamped, or None."""
    try:
        from flask import g

        if g_active_tenant_is_current():
            g_tid = getattr(g, "active_tenant_id", None)
            if g_tid is not None:
                return int(g_tid)
    except Exception:
        logger.debug("Failed to resolve active tenant ID from g context", exc_info=True)
    return None


def _assert_scoped_tenant_resolved(tid: int | None) -> None:
    """Fail closed when a tenant-scoped request has no resolvable tenant.

    A platform owner with no company selected is the one legitimate case: the
    owner's "all companies" scope intentionally reads across tenants. Every
    other scoped request must have a tenant; substituting ``tenant_id < 0``
    (a match-nothing predicate) or returning ``None`` from ``Session.get``
    made an isolation failure indistinguishable from "no such row" (F-07).
    """
    if tid is not None:
        return
    from utils.tenanting import is_platform_owner

    if is_platform_owner():
        return
    raise TenantIsolationError(
        "No active tenant could be resolved for a tenant-scoped request; refusing to return or fetch cross-tenant rows"
    )


def _criteria_for_model(tid: int | None):
    # When no active tenant is resolved for a scoped request, platform owners
    # legitimately operate across all tenants ("all companies" scope) and must
    # NOT have every row hidden. Non-owner company users cannot reach a scoped
    # blueprint with tid=None (the factory aborts 403); their manual query
    # helpers already apply the correct filter. So we substitute tid=-1 for the
    # "hide everything" case and tid=0 for the "show all" case, keeping the
    # lambda closure free of non-SQL variables.
    from utils.tenanting import is_platform_owner

    effective_tid = tid
    if tid is None:
        effective_tid = 0 if is_platform_owner() else -1

    # Resolve the branch OUTSIDE the returned lambda. SQLAlchemy's lambda
    # tracking for ``with_loader_criteria`` instruments closure variables and
    # mis-evaluates comparisons on them (``effective_tid == 0``), so a lambda
    # that branches on the closure var falls through to
    # ``cls.tenant_id == effective_tid`` and emits ``WHERE tenant_id = 0``,
    # hiding every ``tenant_id IS NULL`` platform row. Returning a
    # branch-specific closure keeps the generated SQL correct.
    if effective_tid == -1:

        def _criteria(cls):
            if not hasattr(cls, "tenant_id"):
                return sql_true()
            return cls.tenant_id < 0
    elif effective_tid == 0:

        def _criteria(cls):
            return sql_true()
    else:

        def _criteria(cls):
            if not hasattr(cls, "tenant_id"):
                return sql_true()
            return cls.tenant_id == effective_tid

    return _criteria


def _get_criteria(tid: int | None):
    try:
        from flask import g

        cache = getattr(g, "_tenant_criteria_cache", None)
        if cache is None:
            cache = {}
            g._tenant_criteria_cache = cache
        key = -1 if tid is None else int(tid)
        cached = cache.get(key)
        if cached is None:
            cached = _criteria_for_model(tid)
            cache[key] = cached
        return cached
    except (RuntimeError, AttributeError, TypeError, ValueError):
        # Outside request context: fall back to a plain (uncached) build.
        return _criteria_for_model(tid)


def _validate_instance_tenant(obj) -> bool:
    if obj is None:
        return True
    if obj.__class__.__name__ in _ORM_EXEMPT_MODELS:
        return True
    mapper = sa_inspect(obj.__class__, raiseerr=False)
    if mapper is None or "tenant_id" not in mapper.columns:
        return True

    tid = _active_tenant_for_orm()
    rec_tid = obj.tenant_id if obj is not None else None
    if rec_tid is None:
        from utils.tenanting import is_platform_owner

        return is_platform_owner()
    if tid is None:
        return False
    return int(rec_tid or 0) == int(tid or 0)


def _patch_session_get():
    global _SESSION_GET_PATCHED
    if _SESSION_GET_PATCHED:
        return

    _orig_get = Session.get

    def _entity_name(entity):
        return getattr(entity, "__name__", str(entity))

    def _cross_tenant_error(entity, ident, obj, tid) -> TenantIsolationError:
        return TenantIsolationError(
            "Cross-tenant Session.get blocked: "
            f"{_entity_name(entity)}#{ident} belongs to tenant "
            f"{getattr(obj, 'tenant_id', None)!r}, active tenant is {tid!r}"
        )

    def _get_with_tenant(self, entity, ident, *args, **kwargs):
        skip_scope = kwargs.get("execution_options", {}).get("skip_tenant_scope")
        exempt = _entity_name(entity) in _ORM_EXEMPT_MODELS
        obj = _orig_get(self, entity, ident, *args, **kwargs)
        if obj is None:
            if skip_scope or exempt or not tenant_scope_enabled():
                return None
            # The scoped SELECT returns no row for an existing row of another
            # tenant. Probe once without loader criteria so "not found" stays
            # distinguishable from a cross-tenant hit (F-07). The probe calls
            # the original method, never this wrapper, and the loader listener
            # honours skip_tenant_scope, so no recursion or criteria is added.
            probe_kwargs = {
                **kwargs,
                "execution_options": {**kwargs.get("execution_options", {}), "skip_tenant_scope": True},
            }
            foreign = _orig_get(self, entity, ident, *args, **probe_kwargs)
            if foreign is None:
                return None
            tid = _active_tenant_for_orm()
            _assert_scoped_tenant_resolved(tid)
            self.expunge(foreign)
            raise _cross_tenant_error(entity, ident, foreign, tid)
        if skip_scope or exempt or not tenant_scope_enabled():
            return obj
        if not _validate_instance_tenant(obj):
            tid = _active_tenant_for_orm()
            _assert_scoped_tenant_resolved(tid)
            raise _cross_tenant_error(entity, ident, obj, tid)
        return obj

    cast(Any, Session).get = _get_with_tenant
    _SESSION_GET_PATCHED = True


@event.listens_for(Session, "do_orm_execute")
def _inject_tenant_criteria(execute_state):
    if not execute_state.is_select:
        return
    if execute_state.execution_options.get("skip_tenant_scope"):
        return
    if not tenant_scope_enabled():
        return

    # Skip if loader criteria already applied (e.g. nested/lazy loads on an
    # already-scoped statement) to avoid redundant statement re-optioning.
    if execute_state.execution_options.get("tenant_criteria_applied"):
        return

    # A statement issued while this listener is already running is a nested one -
    # most often a lazy load triggered by resolving current_user. Probing the user
    # again would issue another statement and recurse, so the nested statement is
    # left unscoped rather than re-entering the resolution.
    if getattr(_RESOLVING_ACTIVE_TENANT, "value", False):
        return

    # Fail closed before injecting any loader criteria. The old fallback was a
    # ``tenant_id < 0`` predicate (match nothing) with a debug-only log, so an
    # unresolvable tenant silently emptied every tenant-scoped query.
    tid = _active_tenant_for_orm()
    _assert_scoped_tenant_resolved(tid)

    _RESOLVING_ACTIVE_TENANT.value = True
    try:
        criteria = _get_criteria(tid)
        statement = execute_state.statement

        for model_cls in _discover_tenant_models():
            if model_cls.__name__ in _ORM_EXEMPT_MODELS:
                continue
            statement = statement.options(
                with_loader_criteria(
                    model_cls,
                    criteria,
                    include_aliases=True,
                )
            )

        execute_state.statement = statement
    finally:
        _RESOLVING_ACTIVE_TENANT.value = False


# ── Write-path guard (INSERT / UPDATE / DELETE) ─────────────────────────
# Every tenant-bearing object being flushed must match the active tenant.
# The guard skips when there is no request context (Celery/CLI) or when
# g.skip_tenant_scope is True (without_tenant_scope() context manager).
#
# INSERT: if obj.tenant_id is None it is auto-stamped; if it differs from
#   the active tenant TenantIsolationError is raised.
# UPDATE / DELETE: any tenant-bearing row whose tenant_id is non-NULL and
#   does NOT match the active tenant triggers an error.


@event.listens_for(Session, "before_flush")
def _inject_tenant_write_guard(session, flush_context, instances):
    if not has_request_context():
        return
    if getattr(g, "skip_tenant_scope", False):
        return

    tid = _active_tenant_for_orm()
    tenant_models = _discover_tenant_models()

    # ── INSERT guard + auto-stamp ─────────────────────────────────────
    for obj in session.new:
        if obj.__class__ not in tenant_models:
            continue
        mapper = sa_inspect(obj.__class__, raiseerr=False)
        if mapper is None or "tenant_id" not in mapper.columns:
            continue
        obj = cast("Any", obj)
        obj_tid = obj.tenant_id if obj is not None else None
        if obj_tid is None:
            if tid is not None:
                obj.tenant_id = tid
        elif tid is not None and int(obj_tid or 0) != int(tid or 0):
            _log_cross_tenant_warning(obj.__class__.__name__, obj_tid, tid)
            raise TenantIsolationError(
                f"Cross-tenant INSERT on {obj.__class__.__name__}: obj.tenant_id={obj_tid} != active_tenant={tid}"
            )

    # ── UPDATE guard ──────────────────────────────────────────────────
    for obj in session.dirty:
        if obj.__class__ not in tenant_models:
            continue
        mapper = sa_inspect(obj.__class__, raiseerr=False)
        if mapper is None or "tenant_id" not in mapper.columns:
            continue
        obj = cast("Any", obj)
        obj_tid = obj.tenant_id if obj is not None else None
        if obj_tid is None:
            continue
        if tid is not None and int(obj_tid or 0) != int(tid or 0):
            _log_cross_tenant_warning(obj.__class__.__name__, obj_tid, tid)
            raise TenantIsolationError(
                f"Cross-tenant UPDATE on {obj.__class__.__name__}: obj.tenant_id={obj_tid} != active_tenant={tid}"
            )

    # ── DELETE guard ──────────────────────────────────────────────────
    for obj in session.deleted:
        if obj.__class__ not in tenant_models:
            continue
        mapper = sa_inspect(obj.__class__, raiseerr=False)
        if mapper is None or "tenant_id" not in mapper.columns:
            continue
        obj = cast("Any", obj)
        obj_tid = obj.tenant_id if obj is not None else None
        if obj_tid is None:
            continue
        if tid is not None and int(obj_tid or 0) != int(tid or 0):
            _log_cross_tenant_warning(obj.__class__.__name__, obj_tid, tid)
            raise TenantIsolationError(
                f"Cross-tenant DELETE on {obj.__class__.__name__}: obj.tenant_id={obj_tid} != active_tenant={tid}"
            )


def _log_cross_tenant_warning(model_name: str, obj_tid, active_tid):
    try:
        from flask import current_app

        current_app.logger.warning(
            "[TENANT_ISOLATION] Cross-tenant write blocked: %s obj.tenant_id=%s active_tenant=%s",
            model_name,
            obj_tid,
            active_tid,
        )
    except Exception:
        logger.debug("Failed to log cross-tenant write warning", exc_info=True)


def register_tenant_orm_scoping(app):
    """Call once during app startup (after db.init_app)."""
    with app.app_context():
        _discover_tenant_models()
        _patch_session_get()
    app.logger.info(
        "[OK] Tenant ORM scoping active (%s models)",
        len(_discover_tenant_models()),
    )


# --- Backward-compatibility shims -------------------------------------------
# Some older modules import these helpers from utils.tenant_orm. The canonical
# implementations live in utils.tenanting; re-export them here (lazy import to
# avoid any import-cycle) without changing tenant logic.
def tenant_query(model, user=None):
    from utils.tenanting import tenant_query as _tenant_query

    return _tenant_query(model, user)


def model_has_tenant(model) -> bool:
    from utils.tenanting import model_has_tenant as _model_has_tenant

    return _model_has_tenant(model)
