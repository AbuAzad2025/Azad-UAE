import hashlib
import json
import logging
from datetime import date, datetime
from decimal import Decimal
from functools import wraps

from flask import current_app, g, has_request_context, request

from extensions import cache

logger = logging.getLogger(__name__)

# Explicit marker for a request (or code path) where no canonical tenant could
# be resolved. It can never collide with a real tenant's ``tenant:<id>`` scope,
# so a tenant-less call can never read or overwrite a tenant's cache entry.
_NO_TENANT_SALT = "no-tenant"


def _tenant_cache_salt() -> str:
    """Return the active tenant id as a cache salt to prevent cross-tenant leakage.

    Replaces: None (new security fix — cross-tenant cache poisoning).
    """
    if has_request_context():
        tid = getattr(g, "active_tenant_id", None) or getattr(g, "tenant_id", None)
        if tid is not None:
            return str(tid)
    return ""


def _visibility_cache_salt() -> str:
    """Salt covering everything a cached view is allowed to vary by.

    The tenant id alone is not sufficient. Two more dimensions change what a
    tenant-scoped view may return, and both were missing from the key:

    * **Branch scope** — a tenant-wide user (``branch_id IS NULL``) and a
      branch-5 manager share a tenant, so a tenant-wide response was served to
      the branch manager, exposing rows the branch restriction exists to hide.
    * **The query string** — endpoints such as ``/api/analytics/top-customers``
      read ``?limit=`` / ``?page=`` / ``?days=`` from ``request.args`` inside the
      view body rather than as view arguments, so ``args``/``kwargs`` in the
      decorator are ``()`` and every variant collided on one entry. Callers
      silently received whichever variant happened to be cached first.
    """
    if not has_request_context():
        return _tenant_cache_salt()

    from flask_login import current_user

    from utils.branching import branch_scope_id_for

    try:
        branch = branch_scope_id_for(current_user)
    except Exception:  # pragma: no cover - anonymous/edge sessions
        branch = None

    query_string = request.query_string.decode("utf-8", "replace")
    return f"{_tenant_cache_salt()}|b={branch}|q={query_string}"


def _normalize_for_key(value):
    """Return a deterministic, JSON-serializable representation of *value*.

    Args and kwargs arrive as tuples/dicts that may contain ORM rows, Decimals,
    dates or arbitrary objects. A plain ``str()`` is not stable (it embeds
    memory addresses for objects) and would otherwise make identical calls
    produce different keys. The whole normalized payload is hashed by
    :func:`build_cache_key`, so no raw value — and no secret — lands in the key.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return f"decimal:{value}"
    if isinstance(value, datetime):
        return f"datetime:{value.isoformat()}"
    if isinstance(value, date):
        return f"date:{value.isoformat()}"
    if isinstance(value, (list, tuple)):
        return [_normalize_for_key(item) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _normalize_for_key(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (set, frozenset)):
        return sorted((_normalize_for_key(item) for item in value), key=repr)
    # Identify persisted objects by primary key so the same row yields the same
    # key across processes. Fall back to a type-qualified repr for value objects.
    pk = getattr(value, "id", None)
    if pk is not None:
        return f"{type(value).__name__}:{pk}"
    return f"{type(value).__name__}:{repr(value)}"


def _json_key_fallback(value):
    """Last-resort encoder for values :func:`_normalize_for_key` did not handle."""
    return f"{type(value).__name__}:{repr(value)}"


def _canonical_scope_salt() -> str:
    """Tenant + branch/store scope salt, resolved from canonical sources.

    The tenant id comes from :func:`utils.tenanting.get_active_tenant_id`
    (not a bare ``g`` attribute), so it agrees with the scope the query layer
    enforces. Branch/store scope comes from
    :func:`utils.branching.branch_scope_id_for` with a ``g``/``session``
    fallback, and degrades to explicit markers rather than an empty string.

    Outside a request context there is no ambient scope, so the deterministic
    ``no-tenant|branch:unknown`` marker is used; this keeps CLI/background calls
    cacheable without letting them share a key with a scoped request.
    """
    tenant = _NO_TENANT_SALT
    branch = "branch:unknown"
    if has_request_context():
        try:
            from utils.tenanting import get_active_tenant_id

            tid = get_active_tenant_id()
        except Exception:
            tid = None
        if tid is not None:
            try:
                tenant = f"tenant:{int(tid)}"
            except (TypeError, ValueError):
                tenant = "no-tenant"

        try:
            from utils.branching import branch_scope_id_for

            bid = branch_scope_id_for()
        except Exception:
            bid = None
        if bid is None:
            # Secondary in-request markers for store/branch scope.
            try:
                from flask import g, session

                bid = (
                    getattr(g, "active_branch_id", None)
                    or getattr(g, "branch_id", None)
                    or getattr(g, "active_store_id", None)
                    or getattr(g, "store_id", None)
                    or session.get("active_branch_id")
                    or session.get("active_store_id")
                )
            except Exception:
                bid = None
        if bid is None:
            branch = "branch:none"
        else:
            try:
                branch = f"branch:{int(bid)}"
            except (TypeError, ValueError):
                branch = f"branch:{bid}"
    return f"{tenant}|{branch}"


def build_cache_key(func_name, args, kwargs, *, key_prefix=None, extra_salt=""):
    """Build a deterministic, scope-salted cache key.

    The key is ``<prefix>:<sha256 digest>``. The digest covers the canonical
    tenant/branch scope, an optional caller-supplied salt (used by
    ``cached_query`` for the query string) and the normalized args/kwargs of the
    call. Because only a digest is emitted, no raw argument — especially no
    secret — is ever written into a cache key.
    """
    payload = {
        "scope": _canonical_scope_salt(),
        "extra": extra_salt,
        "args": _normalize_for_key(args),
        "kwargs": _normalize_for_key(kwargs),
    }
    raw = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_json_key_fallback,
    )
    digest = hashlib.sha256(raw.encode(), usedforsecurity=False).hexdigest()
    return f"{key_prefix or func_name}:{digest}"


def cached_query(timeout=300, key_prefix=None):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            cache_key = build_cache_key(
                f.__name__,
                args,
                kwargs,
                key_prefix=key_prefix,
                # Visibility salt still carries the query string for view
                # functions that read ?limit= / ?page= inside their body.
                extra_salt=_visibility_cache_salt(),
            )

            try:
                result = cache.get(cache_key)
            except Exception as e:
                # Cache backend down (e.g. Redis refused) must never 500 a page —
                # treat as a miss and serve from source (mirrors the set() guard below).
                current_app.logger.warning(f"Cache get failed for key {cache_key}: {str(e)}")
                result = None
            if result is not None:
                return result

            result = f(*args, **kwargs)
            try:
                cache.set(cache_key, result, timeout=timeout)
            except Exception as e:
                # If caching fails (e.g. UnboundLocalError in cachelib), log it but don't crash
                current_app.logger.warning(f"Cache set failed for key {cache_key}: {str(e)}")
            return result

        return decorated_function

    return decorator


def invalidate_cache(key_pattern):
    try:
        from extensions import cache

        if hasattr(cache, "delete_many"):
            cache.delete_many(key_pattern)
        elif hasattr(cache, "delete"):
            cache.delete(key_pattern)
    except Exception:
        logger.warning("Failed to invalidate cache for pattern: %s", key_pattern, exc_info=True)
