"""Safe redirect helpers — prevent open redirects."""

from urllib.parse import unquote, urlparse

from flask import url_for


def is_safe_redirect_url(url: str | None) -> bool:
    """Allow same-app relative paths only (reject protocol-relative and off-site URLs).

    The value is percent-decoded *before* validation: encoded separators such as
    ``/%5c/evil.example`` or ``/%2f%2fevil.example`` must not smuggle an
    off-site target past the simple prefix check.
    """
    if not url:
        return False
    decoded = unquote(url.strip())
    if not decoded or "\\" in decoded:
        return False
    if decoded == "/":
        return True
    if not decoded.startswith("/") or decoded.startswith("//"):
        return False
    parsed = urlparse(decoded)
    return not (parsed.scheme or parsed.netloc)


def safe_redirect_target(url: str | None, default_endpoint: str = "main.dashboard", **url_kwargs):
    """Return a safe redirect target URL or url_for(default)."""
    if is_safe_redirect_url(url):
        return url
    return url_for(default_endpoint, **url_kwargs)
