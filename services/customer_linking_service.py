"""Optional, additive identity linking between commercial roles and Customer.

A ``Supplier`` or a company-level ``Partner`` may OPTIONALLY reference a
separate, independent ``Customer`` describing the same verified party. This is
an identity relationship, not a financial transaction:

* ordinary Supplier/Partner creation never creates a Customer;
* linking an existing Customer creates zero Customers;
* explicit linked-customer creation creates exactly one Customer;
* no journal entry, balance mutation, invoice, payment, commission or profit
  distribution is created by linking itself;
* no automatic bidirectional synchronization and no recursive creation hooks;
* no merging by matching name or phone; no automatic backfill.

The new optional ``customer_id`` column is separate from
``Customer.partner_id`` (the commission dual-role link to a company-level
Partner) and from every financial foreign key. Same-tenant isolation and the
"no silent relinking" rule are enforced here. All writes use ``flush()`` only;
callers wrap the operation in ``atomic_transaction``.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.exc import IntegrityError

from extensions import db
from models import Customer, Partner, Supplier
from utils.db_safety import lock_row_for_update

__all__ = [
    "CustomerLinkingError",
    "link_existing_customer",
    "create_linked_customer",
    "unlink_customer",
    "get_linked_customer",
]

# Commercial owners that may carry an optional Customer link.
_LINKABLE_OWNER_MODELS = (Supplier, Partner)

# Customer types that exist; a linked customer is a normal customer and never
# silently reclassifies an existing merchant/product-partner. We only ever
# CREATE a regular customer here; linking never changes customer_type.
_CREATE_CUSTOMER_TYPE = "regular"


class CustomerLinkingError(ValueError):
    """An optional customer link is invalid or not allowed."""


def _check_owner(owner) -> None:
    if owner is None:
        raise CustomerLinkingError("no commercial record to link")
    if not isinstance(owner, _LINKABLE_OWNER_MODELS):
        raise CustomerLinkingError("only Supplier or company-level Partner can link a Customer")
    if getattr(owner, "id", None) is None:
        raise CustomerLinkingError("the commercial record must be saved before linking a Customer")


def _locked_owner(owner):
    """Re-read and lock the owner row; never trust in-memory state."""
    return lock_row_for_update(type(owner), owner.id, label=f"{type(owner).__name__}({owner.id})")


def _owner_tenant_id(owner) -> int:
    tenant_id = getattr(owner, "tenant_id", None)
    if tenant_id is None:
        raise CustomerLinkingError("commercial record has no tenant")
    return int(tenant_id)


def _verify_customer_in_tenant(customer_id, tenant_id) -> Customer:
    try:
        customer_id = int(customer_id)
    except (TypeError, ValueError) as exc:
        raise CustomerLinkingError("invalid customer id") from exc
    customer = db.session.get(Customer, customer_id)
    if customer is None:
        raise CustomerLinkingError("customer not found")
    if customer.tenant_id != tenant_id:
        # Cross-tenant linking is a P0 isolation violation; refuse.
        raise CustomerLinkingError("customer belongs to a different tenant")
    return customer


def get_linked_customer(owner) -> Customer | None:
    """Return the linked Customer, or None; never trust a stale/cross-tenant id."""
    _check_owner(owner)
    customer_id = getattr(owner, "customer_id", None)
    if not customer_id:
        return None
    customer = db.session.get(Customer, customer_id)
    if customer is None:
        return None
    if customer.tenant_id != _owner_tenant_id(owner):
        return None
    return customer


def link_existing_customer(owner, customer_id) -> Customer:
    """Link an existing verified Customer to ``owner``; create nothing.

    Idempotent for repeats: linking the same Customer again returns it. No
    silent relinking: linking a *different* Customer while one is already
    linked raises; the caller must explicitly ``unlink_customer`` first.
    Tenant isolation is enforced. Linking has no financial effect.
    """
    _check_owner(owner)
    locked = _locked_owner(owner)
    tenant_id = _owner_tenant_id(locked)
    customer = _verify_customer_in_tenant(customer_id, tenant_id)

    current = getattr(locked, "customer_id", None)
    if current == customer.id:
        db.session.flush()
        return customer
    if current is not None:
        raise CustomerLinkingError("already linked to a customer; unlink first")

    locked.customer_id = customer.id
    try:
        db.session.flush()
    except IntegrityError as exc:
        # Let atomic_transaction() roll back the savepoint; raising here is
        # enough. db.session.rollback() is reserved for utils/db_safety.py.
        raise CustomerLinkingError(
            "this customer is already linked to another commercial record in this tenant"
        ) from exc
    return customer


def create_linked_customer(
    owner,
    *,
    name: str,
    name_ar: str | None = None,
    customer_type: str = _CREATE_CUSTOMER_TYPE,
) -> Customer:
    """Explicitly create exactly one Customer and link it to ``owner``.

    Atomic and idempotent. Repeated and concurrent duplicate calls for the
    same owner reuse the already-linked Customer. The owner row is locked
    (``SELECT FOR UPDATE``) and re-read under the lock, so two simultaneous
    requests serialize: the second observes the link created by the first and
    reuses it instead of creating a second Customer. The new Customer has a
    zero balance and triggers no journal, payment, commission or
    distribution. ``customer_type`` defaults to ``regular``; existing
    merchant/product-partner classifications are never altered. Callers must
    wrap this in ``atomic_transaction``.
    """
    _check_owner(owner)
    name = (name or "").strip()
    if not name:
        raise CustomerLinkingError("a customer name is required")

    locked = _locked_owner(owner)
    tenant_id = _owner_tenant_id(locked)

    # Re-check under the row lock for concurrent-duplicate prevention.
    already = getattr(locked, "customer_id", None)
    if already:
        existing = db.session.get(Customer, already)
        if existing is not None and existing.tenant_id == tenant_id:
            db.session.flush()
            return existing

    customer = Customer(
        tenant_id=tenant_id,
        name=name,
        name_ar=(name_ar or None),
        customer_type=(customer_type or _CREATE_CUSTOMER_TYPE),
        is_active=True,
        balance=Decimal("0"),
    )
    db.session.add(customer)
    db.session.flush()  # assign PK

    locked.customer_id = customer.id
    try:
        db.session.flush()
    except IntegrityError as exc:
        # Let atomic_transaction() roll back the savepoint; raising here is
        # enough. db.session.rollback() is reserved for utils/db_safety.py.
        raise CustomerLinkingError(
            "this customer is already linked to another commercial record in this tenant"
        ) from exc
    return customer


def unlink_customer(owner) -> bool:
    """Remove the optional link; never touches financial history.

    The commercial record and any Customer both remain; nothing already posted
    to either is altered. Returns False when there was no link.
    """
    _check_owner(owner)
    locked = _locked_owner(owner)
    if not getattr(locked, "customer_id", None):
        return False
    locked.customer_id = None
    db.session.flush()
    return True
