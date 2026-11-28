"""Per-tenant GL query and document helpers."""

from __future__ import annotations

from werkzeug.exceptions import Forbidden

from utils import tenanting
from utils.logger import log_security
from utils.tenanting import get_active_tenant_id


def active_tenant_id(user=None):
    return get_active_tenant_id(user)


def _safe_tenant_id(tid):
    """Return an integer tenant id, or ``None`` for a missing/invalid one.

    A negative id is the same as no tenant here: ``apply_tenant_scope`` uses
    ``tenant_id < 0`` to make an unscoped platform-owner query return no rows.
    GL queries must do the same instead of quietly dropping the predicate.
    """
    if tid is None:
        return None
    try:
        value = int(tid)
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    return value


def assert_caller_tenant(tenant_id, *, user=None):
    """Refuse a caller whose active tenant differs from a derived tenant.

    Services derive the tenant from a record (entry, customer, product, …) and
    callers supply one too. If both are present they must agree; a disagreement
    is a cross-tenant write attempt and is refused. Background callers (boot
    seeding, Celery tasks) have no active tenant: they carry an explicit tenant
    and cannot cross a request boundary, so the derived tenant stands. Routes
    that need an authenticated tenant call ``require_active_tenant_id``
    themselves before reaching a service.
    """
    derived = _safe_tenant_id(tenant_id)
    if derived is None:
        raise Forbidden(description="لا توجد شركة نشطة مرتبطة بهذا الحساب.")
    try:
        active = tenanting.require_active_tenant_id(user)
    except Forbidden:
        # No active tenant to compare against (boot/seed/background callers,
        # or a request that has not selected a tenant). The derived tenant is
        # explicit and cannot cross a request boundary here; routes that need
        # an authenticated tenant call require_active_tenant_id themselves.
        active = None
    if active is not None:
        active = _safe_tenant_id(active)
        if active != derived:
            log_security(
                "Cross-tenant GL operation blocked",
                tenant_id=active,
                event="cross_tenant_attempt",
                derived_tenant_id=derived,
            )
            raise Forbidden(description="لا يمكن تنفيذ العملية على شركة أخرى.")
    return derived


def scope_gl_accounts(query, user=None, tenant_id=None):
    from models import GLAccount

    tid = _safe_tenant_id(tenant_id if tenant_id is not None else active_tenant_id(user))
    if tid is None:
        return query.filter(GLAccount.tenant_id < 0)
    return query.filter(GLAccount.tenant_id == tid)


def scope_journal_entries(query, user=None, tenant_id=None):
    from models import GLJournalEntry

    tid = _safe_tenant_id(tenant_id if tenant_id is not None else active_tenant_id(user))
    if tid is None:
        return query.filter(GLJournalEntry.tenant_id < 0)
    return query.filter(GLJournalEntry.tenant_id == tid)


def get_gl_account_by_code(code, tenant_id=None, user=None):
    """Look up a chart account. Never falls back to an arbitrary tenant's row.

    A code like ``1130`` is only unique *within* a tenant; returning the first
    cross-tenant match would give a report one company's account under another
    company's numbers. Without a tenant context there is no answer, so return
    ``None`` instead of guessing.
    """
    from models import GLAccount

    tid = _safe_tenant_id(tenant_id if tenant_id is not None else active_tenant_id(user))
    if tid is None:
        return None
    q = GLAccount.query.filter_by(code=str(code))
    q = q.filter_by(tenant_id=tid)
    return q.first()


def reverse_document_gl(reference_type, reference_id, description, tenant_id=None):
    """Reverse GL entries for a document — raises on failure."""
    from services.gl_service import GLService

    types = reference_type if isinstance(reference_type, list | tuple) else [reference_type]
    for ref in types:
        GLService.reverse_entry(
            reference_type=ref,
            reference_id=reference_id,
            description=description,
            tenant_id=tenant_id,
        )


def default_report_date_range(days=90):
    from datetime import date, timedelta

    end = date.today()
    start = end - timedelta(days=days)
    return start.isoformat(), end.isoformat()


def scoped_model_query(model, user=None, tenant_id=None):
    from utils.tenanting import model_has_tenant, tenant_query

    if model_has_tenant(model):
        return tenant_query(model, user)
    return model.query


def gl_account_query(user=None, tenant_id=None):
    from models import GLAccount

    return scope_gl_accounts(GLAccount.query, user=user, tenant_id=tenant_id)


def gl_entry_query(user=None, tenant_id=None):
    from models import GLJournalEntry

    return scope_journal_entries(GLJournalEntry.query, user=user, tenant_id=tenant_id)
