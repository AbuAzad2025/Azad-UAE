"""Tenant-aware GL helpers used by GLService."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime

from flask_babel import gettext

from extensions import db
from models import GLAccount, GLJournalEntry

logger = logging.getLogger(__name__)

_ENTRY_NUMBER_RE = re.compile(r"^JE-(\d{4})-(\d+)$")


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
    entry_date = entry_date or datetime.now(UTC)
    y = entry_date.strftime("%Y")
    query = GLJournalEntry.query.filter(GLJournalEntry.entry_number.like(f"JE-{y}-%"))
    if tenant_id is not None:
        query = query.filter(GLJournalEntry.tenant_id == int(tenant_id))
    latest = query.order_by(GLJournalEntry.entry_number.desc()).with_for_update(of=GLJournalEntry).first()
    last_num = 0
    if latest:
        match = _ENTRY_NUMBER_RE.match(latest.entry_number or "")
        if match:
            last_num = int(match.group(2))
        else:
            err = ValueError(f"Unparseable entry_number: {latest.entry_number}")
            import sys
            import traceback

            sys.stderr.write(f"[GL_HELPERS_WARNING] Failed to parse entry_number '{latest.entry_number}': {err}\n")
            traceback.print_exc()
            try:
                from services.logging_core import LoggingCore

                LoggingCore.log_error(
                    message=str(err),
                    category="GL",
                    source="services.gl_helpers.next_entry_number.parse_entry_number",
                    level="WARNING",
                    exception=err,
                )
            except Exception:
                logger.warning(
                    "Failed to log journal entry number parse error via LoggingCore",
                    exc_info=True,
                )
    return f"JE-{y}-{last_num + 1:04d}"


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
