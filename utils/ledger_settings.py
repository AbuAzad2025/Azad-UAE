"""Persistence for the ledger settings page.

Only the settings backed by a real ``SystemSettings`` column are saved. The
page also shows controls that no column backs; those are rendered disabled so
a save button never promises a change nothing would read.
"""

from __future__ import annotations

from utils.db_safety import atomic_transaction

# form field -> cast. Every name here is a real SystemSettings column.
LEDGER_SETTING_FIELDS: dict[str, type] = {
    "decimal_places": int,
    "date_format": str,
    "default_language": str,
    "session_timeout": int,
    "max_login_attempts": int,
    "backup_frequency": str,
}


def save_ledger_settings(form) -> int:
    """Write the supported fields of ``form``; returns how many were saved."""
    from models.system_settings import SystemSettings

    settings = SystemSettings.get_current()
    saved = 0
    with atomic_transaction("ledger_settings"):
        for field, cast in LEDGER_SETTING_FIELDS.items():
            if field not in form:
                continue
            setattr(settings, field, cast(form.get(field)))
            saved += 1
    return saved
