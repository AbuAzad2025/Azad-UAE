"""Wave 4B — explicit AuditLog invariants and safe action display."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from models.audit import AuditLog


def _row(**kwargs) -> AuditLog:
    values = {
        "action": "update",
        "table_name": "products",
        "record_id": 1,
        "created_at": datetime.now(UTC),
    }
    values.update(kwargs)
    return AuditLog(**values)


def test_nullable_tenant_is_platform_only():
    assert AuditLog.tenant_is_optional("system_init") is True
    assert AuditLog.tenant_is_optional("platform_maintenance") is True
    assert AuditLog.tenant_is_optional("update") is False
    assert AuditLog.tenant_is_optional(None) is False


def test_tenant_action_without_tenant_violates_invariant():
    row = _row(tenant_id=None)
    assert any("NULL tenant_id" in problem for problem in row.validate_invariants())
    with pytest.raises(ValueError, match="NULL tenant_id"):
        row.assert_invariants()


def test_platform_action_without_tenant_is_valid():
    row = _row(action="system_init", tenant_id=None)
    assert row.validate_invariants() == []
    row.assert_invariants()


def test_user_facing_action_drops_raw_exception_text():
    row = _row(action='Traceback (most recent call last)\n  File "x.py"\nboom')
    assert row.user_facing_action == "error"
    assert any("raw exception text" in problem for problem in row.validate_invariants())
    with pytest.raises(ValueError, match="raw exception text"):
        row.assert_invariants()
