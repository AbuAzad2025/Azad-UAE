"""Platform-wide maintenance mode.

When the owner enables it on ``/owner/system-config`` every tenant surface
answers 503 with the maintenance page, while the surfaces that must keep
working stay reachable:

* ``auth`` - the owner has to be able to sign in to switch it off;
* ``owner`` - the console that carries the switch itself;
* ``billing_webhooks`` - a payment must never be lost to a maintenance window;
* ``language`` - so the notice can be read in either language;
* static files and the health endpoints - monitoring keeps its answer.

The check is cached on ``g`` for the request, so the gate and the login banner
share one query.
"""

from __future__ import annotations

import logging

from flask import g

logger = logging.getLogger(__name__)

ALLOWED_BLUEPRINTS = frozenset({"auth", "owner", "billing_webhooks", "language"})
ALLOWED_PATHS = frozenset({"/api/health", "/api/version", "/health"})


def is_maintenance_mode() -> bool:
    """True when the platform is in maintenance mode (one query per request)."""
    if hasattr(g, "_azad_maintenance_mode"):
        return bool(g._azad_maintenance_mode)
    enabled = False
    try:
        from models.system_settings import SystemSettings

        settings = SystemSettings.query.filter_by(is_active=True).first()
        enabled = bool(getattr(settings, "maintenance_mode", False)) if settings is not None else False
    except Exception:
        # A settings read that fails must never take the whole app down, and the
        # failed connection must not leave the session poisoned for the rest of
        # the request.
        enabled = False
        try:
            from utils.db_safety import release_session

            release_session("maintenance settings read failed")
        except Exception:
            logger.debug("Session release after a failed maintenance check also failed", exc_info=True)
    g._azad_maintenance_mode = enabled
    return enabled


def maintenance_denial(blueprint: str):
    """A 503 response while maintenance mode is on, or None to continue."""
    from flask import jsonify, render_template, request
    from flask_login import current_user

    if request.endpoint == "static" or request.path in ALLOWED_PATHS:
        return None
    if not is_maintenance_mode():
        return None
    if (blueprint or "") in ALLOWED_BLUEPRINTS:
        return None
    try:
        from utils.auth_helpers import is_global_owner_user

        if current_user.is_authenticated and is_global_owner_user(current_user):
            return None
    except Exception:
        logger.debug("Owner check failed while evaluating maintenance mode", exc_info=True)
    if request.is_json or request.path.startswith("/api/") or "application/json" in (
        request.headers.get("Accept") or ""
    ):
        return jsonify({"error": "MAINTENANCE", "message": "System is under maintenance."}), 503
    return render_template("errors/maintenance.html"), 503
