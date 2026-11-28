"""Allow-list validation for tenant-controlled print settings.

Print settings are written from operator forms and stored on the tenant. Their
values are interpolated into CSS (``@page`` descriptors and colour
declarations), so an unexpected token is not merely cosmetic: it can break a
stylesheet or smuggle arbitrary content into a rendered document. Every helper
here maps an out-of-list value to a known-good default instead of passing it
through or raising, so one bad form field can never fail a save or corrupt a
print job.
"""

from __future__ import annotations

import re

# The repo-standard allow-list is ``#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?``
# (see routes/store.py and routes/shop.py). Accept the legacy three-digit form
# as well for rows saved before that pattern; every other token falls back.
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

ALLOWED_PAPER_SIZES = frozenset({"A3", "A4", "A5", "Letter"})
ALLOWED_ORIENTATIONS = frozenset({"portrait", "landscape"})

DEFAULT_HEADER_COLOR = "#667eea"
DEFAULT_ACCENT_COLOR = "#764ba2"
DEFAULT_PAPER_SIZE = "A4"
DEFAULT_ORIENTATION = "portrait"


def is_valid_hex_color(value: object) -> bool:
    """True only for ``#RGB`` / ``#RRGGBB`` / ``#RRGGBBAA`` made of hex digits."""
    return isinstance(value, str) and bool(_HEX_COLOR_RE.fullmatch(value))


def normalize_hex_color(value: object, default: str = DEFAULT_HEADER_COLOR) -> str:
    """Return ``value`` when it is a safe hex colour, otherwise ``default``.

    Use this at every write boundary that stores an operator-supplied colour
    in a tenant field later interpolated into CSS.
    """
    if isinstance(value, str) and _HEX_COLOR_RE.fullmatch(value):
        return value
    return default


def normalize_paper_size(value: object, default: str = DEFAULT_PAPER_SIZE) -> str:
    """Return an allow-listed ``@page`` size token, otherwise ``default``."""
    if isinstance(value, str) and value in ALLOWED_PAPER_SIZES:
        return value
    return default


def normalize_orientation(value: object, default: str = DEFAULT_ORIENTATION) -> str:
    """Return an allow-listed ``@page`` orientation token, otherwise ``default``."""
    if isinstance(value, str) and value in ALLOWED_ORIENTATIONS:
        return value
    return default


def safe_page_context(paper_size: object, orientation: object) -> dict[str, str]:
    """Sanitised values for a print stylesheet's ``@page`` rule.

    Use this when building a render context so a template never has to
    interpolate a raw database value into CSS. The template's own allow-list is
    a second line of defence for rows saved before validation existed.
    """
    return {
        "paper_size": normalize_paper_size(paper_size),
        "orientation": normalize_orientation(orientation),
    }
