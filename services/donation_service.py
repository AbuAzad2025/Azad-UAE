"""Platform (tenant-less) donation reads for the public donation routes.

The public ``/donate`` flow deals exclusively with donations that belong to
no tenant (``tenant_id IS NULL``): those rows are the platform's own, and a
tenant-bound row must never be reachable through a public, unauthenticated
URL just because someone knows its id. The lookups therefore resolve a row
and refuse tenant-bound ones in the same place, so a route cannot forget
the second half of the check.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

_PLATFORM_DONATION_STATUSES = ("pending", "confirmed", "completed")


def platform_donation_today_total() -> Decimal:
    """Today's platform donations in USD (pending/confirmed/completed)."""
    from sqlalchemy import func

    from extensions import db
    from models.donation import Donation

    total = (
        db.session.query(func.coalesce(func.sum(Donation.amount_usd), 0))
        .filter(
            Donation.tenant_id.is_(None),
            Donation.status.in_(_PLATFORM_DONATION_STATUSES),
            func.date(Donation.created_at) == datetime.now(UTC).date(),
        )
        .scalar()
    )
    try:
        return Decimal(str(total or 0))
    except Exception:
        return Decimal("0")


def get_platform_donation(donation_id: int | None):
    """The tenant-less donation with this id, or None.

    None covers every refusal the public routes need: no id supplied, no
    such row, or a row bound to a tenant (never public).
    """
    if not donation_id:
        return None
    from extensions import db
    from models.donation import Donation

    donation = db.session.query(Donation).filter_by(id=donation_id).first()
    if donation is None or getattr(donation, "tenant_id", None) is not None:
        return None
    return donation
