"""Custom exceptions for the application."""

from werkzeug.exceptions import HTTPException


class PaymentRequired(HTTPException):
    """402 Payment Required - for subscription/payment failures."""

    code = 402
    description = "Payment Required"


class TenantIsolationError(Exception):
    """The single canonical 403 for tenant isolation violations.

    Deliberately a plain ``Exception`` and not an ``HTTPException``: tenant
    routes re-raise ``HTTPException`` out of their broad ``except`` blocks so
    HTTP failures keep their real status, while ``app.handlers`` maps this
    class *by name* in ``handle_generic_exception`` to a deterministic 403
    (JSON/XHR body ``{"success": False, "error": "Forbidden"}``, HTML 403 page).
    An ``HTTPException`` base would bypass that mapping and be answered by the
    generic HTTP handler with a different body, which callers do not expect.

    ``code``/``description`` are retained so HTTP-style attributes stay stable.
    Originally duplicated in ``utils.tenant_orm`` (as a plain ``Exception``);
    that duplicate is gone, so every issuer raises this one class.
    """

    code = 403
    description = "Tenant isolation violation"


class SecurityBoundaryViolation(Exception):
    """Raised when a cross-tenant or unauthorized data access is detected."""

    def __init__(self, message: str = "Cross-tenant security boundary violated"):
        super().__init__(message)
