"""Test seam for the server-issued AI action confirmation gate.

The dispatcher no longer treats a model-supplied ``confirmed: true`` as an
authorisation: destructive actions need a random token minted by
``issue_confirmation_token`` and held in the Flask session, bound to the
action, the validated arguments, the user and the tenant.

These helpers let unit tests exercise the *real* issuer/consumer and the
argument fingerprint check while substituting the session-backed store with a
plain dict and providing a request context so user/tenant resolution is
identical when the token is minted and when it is burned.
"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

from ai_knowledge.action_dispatcher import issue_confirmation_token


def _validated_args(action_type, args):
    """Mirror the dispatcher's post-validation arguments for a token."""
    clean = {k: v for k, v in (args or {}).items() if k not in ("confirmed", "confirmation_token")}
    try:
        from ai_knowledge.tool_schemas import ACTION_ARG_MODELS, validate_tool_args

        if action_type in ACTION_ARG_MODELS:
            # Pydantic coerces int defaults (e.g. credit_limit=0 -> 0.0) on a
            # second pass. The dispatcher validates the args it receives, so
            # normalise to the exact shape it will fingerprint.
            clean = validate_tool_args(action_type, clean)
            clean = validate_tool_args(action_type, clean)
    except Exception:
        # An invalid payload is refused by the dispatcher before its
        # confirmation gate, so the token is never consulted.
        pass
    return clean


@contextmanager
def ai_confirmation(app):
    """Yield a callable that authorises one dispatch with a real token.

    Usage::

        with ai_confirmation(app) as confirmed:
            result = dispatcher.dispatch(
                "create_customer", confirmed("create_customer", {"name": "Acme"})
            )
    """
    store: dict = {}
    with patch("ai_knowledge.action_dispatcher._confirmation_store", return_value=store), app.test_request_context("/"):

        def confirmed(action_type, args):
            clean = _validated_args(action_type, args)
            token = issue_confirmation_token(action_type, clean)
            assert token, "expected a server-issued confirmation token"
            return {**clean, "confirmation_token": token}

        yield confirmed
