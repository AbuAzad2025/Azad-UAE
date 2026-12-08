"""Tenant-aware GL helpers used by GLService."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from flask_babel import gettext

from extensions import db
from models import GLAccount
from utils.balance_tolerance import balance_tolerance as balance_tolerance

logger = logging.getLogger(__name__)

# ``balance_tolerance`` is re-exported from the canonical util so W2B callers
# (services.gl_service among them) keep their public name; the map itself now
# lives in utils/balance_tolerance.py only.


def resolve_tenant_id(branch_id=None, user_id=None, *, strict=False):
    """Resolve tenant_id safely in multi-tenant mode.

    Priority:
      1) branch_id → Branch.tenant_id
      2) user_id  → User.tenant_id
      3) active tenant context (session / g)
      4) Exactly ONE active tenant in DB → auto-pick it (unless ``strict``)
      5) Zero or >1 active tenants → raise ValueError (never guess)

    ``strict=True`` is mandatory on every posting path (journal creation,
    posting, reversal, stock/payment GL writes): an omitted tenant must never
    be inferred from a one-row database. The sole-tenant auto-pick below is
    reserved for explicit boot/seed callers, which pass ``strict=False``.

    This prevents GL entries from being silently posted to the wrong company.
    """
    tenant_id = None
    if branch_id:
        from models import Branch

        b = db.session.get(Branch, branch_id)
        tenant_id = getattr(b, "tenant_id", None) if b else None
    if tenant_id is None and user_id:
        from models import User

        u = db.session.get(User, user_id)
        tenant_id = getattr(u, "tenant_id", None) if u else None
    if tenant_id is None:
        tenant_id = _active_tenant_context()

    if tenant_id is None and strict:
        raise ValueError(
            "resolve_tenant_id failed: an explicit tenant is required in strict mode. "
            "Provide tenant_id, branch_id, user_id, or an active tenant context."
        )

    if tenant_id is None and not strict:
        # Boot/seed callers opt in explicitly; posting paths pass strict=True
        # and never reach this branch.
        tenant_id = _sole_active_tenant()

    if tenant_id is None:
        raise ValueError("resolve_tenant_id: could not determine tenant_id under any fallback.")

    return int(tenant_id)


def resolve_posting_tenant_id(branch_id=None, user_id=None):
    """Tenant resolver for GL posting paths: auto-pick is never allowed."""
    return resolve_tenant_id(branch_id=branch_id, user_id=user_id, strict=True)


def _active_tenant_context():
    """Read the active tenant from session/g, logging any lookup failure."""
    try:
        from utils.tenanting import get_active_tenant_id

        return get_active_tenant_id()
    except Exception as e:
        import sys
        import traceback

        sys.stderr.write(f"[GL_HELPERS_WARNING] get_active_tenant_id() failed: {e}\n")
        traceback.print_exc()
        try:
            from services.logging_core import LoggingCore

            LoggingCore.log_error(
                message=str(e),
                category="GL",
                source="services.gl_helpers.resolve_tenant_id.get_active_tenant_id",
                level="WARNING",
                exception=e,
            )
        except Exception:
            logger.warning("Failed to log tenant ID resolution error via LoggingCore", exc_info=True)
        return None


def _sole_active_tenant():
    """Auto-pick for explicit boot/seed callers only; never on a posting path.

    A one-row database is not proof of intent: the day a second tenant is
    created, every caller that relied on this pick would post into the wrong
    company. The warning makes the dependency visible in the logs.
    """
    try:
        from models import Tenant

        active_count = Tenant.query.filter_by(is_active=True).count()
        if active_count == 1:
            t = Tenant.query.filter_by(is_active=True).first()
            if t is not None:
                logger.warning(
                    "GL tenant auto-pick used for tenant %s; posting paths must pass an explicit tenant",
                    t.id,
                )
            return t.id if t else None
        if active_count == 0:
            raise ValueError(
                "resolve_tenant_id failed: no active tenants in database. "
                "Cannot create GL entries without a tenant context."
            )
        raise ValueError(
            f"resolve_tenant_id failed: {active_count} active tenants found. "
            "Auto-selecting one would post to the wrong company. "
            "Please provide an explicit branch_id, user_id, or active tenant context."
        )
    except ValueError:
        raise
    except Exception as e:
        raise RuntimeError(f"resolve_tenant_id database lookup failed: {e}") from e


def get_account(code, tenant_id=None):
    code = str(code)
    if tenant_id is not None:
        return GLAccount.query.filter_by(code=code, tenant_id=int(tenant_id)).first()
    tenant_id = resolve_tenant_id()
    return GLAccount.query.filter_by(code=code, tenant_id=int(tenant_id)).first()


def next_entry_number(tenant_id, entry_date=None):
    """Allocate the next journal-entry number from a row-locked counter.

    The number format is unchanged: ``JE-{YYYY}-{NNNN}``. Allocation now goes
    through ``DocumentSequenceService.next_number`` — a per-tenant
    ``DocumentSequence`` counter row locked with ``SELECT ... FOR UPDATE``
    (``populate_existing`` plus a savepoint retry when two first-time writers
    race to create the row). This replaces the old ``MAX(entry_number) + 1``
    scan: on an empty table, or under concurrent inserts, both writers used to
    compute the same number and collide on the unique index with a 500 and a
    full rollback.

    The counter row is created and incremented with ``flush()`` only, inside
    the caller's transaction — this function never commits, so a failed
    posting rolls the counter back together with the rest of the entry.
    """
    from services.document_sequence_service import DocumentSequenceService

    if tenant_id is None:
        # Preserve the legacy convenience for callers that still omit a tenant;
        # posting paths always pass one explicitly.
        tenant_id = resolve_tenant_id()
    entry_date = entry_date or datetime.now(UTC)

    # Journal numbers are unique per tenant for the life of the tenant. The
    # yearly reset infers "last period" from the row's wall-clock updated_at,
    # so a posting dated in a year the clock has not reached yet (the
    # fiscal-closing entry is dated the first day of the new year) reset the
    # counter on every call and re-proposed JE-{year}-0001 - a duplicate key
    # that also blocked reversing the closing entry (AUD-029). A monotonic
    # counter keeps the posting year inside the number while making it
    # collision-free across years, reopenings and concurrent writers;
    # allocation stays the same locked, transactional counter.
    seq = DocumentSequenceService.get_or_create(int(tenant_id), "gl_entry", prefix="JE")
    if seq is not None and seq.counter_reset != "never":
        seq.counter_reset = "never"
        db.session.flush()

    return DocumentSequenceService.next_number(
        tenant_id=int(tenant_id),
        code="gl_entry",
        prefix="JE",
        date=entry_date,
    )


def assert_period_open(entry_date, tenant_id, *, allow_closed_period: bool = False):
    if tenant_id is None or allow_closed_period:
        return
    dt = entry_date if isinstance(entry_date, datetime) else datetime.now(UTC)
    from models.gl import GLPeriod

    closed = GLPeriod.query.filter_by(
        tenant_id=int(tenant_id),
        year=dt.year,
        month=dt.month,
        is_closed=True,
    ).first()
    if closed:
        raise ValueError(gettext(f"الفترة المحاسبية {dt.year}-{dt.month:02d} مقفلة."))
