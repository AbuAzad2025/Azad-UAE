"""Wave 4B — explicit ErrorAuditLog invariants and safe read-side messages."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from models.error_audit_log import ErrorAuditLog


def _row(**kwargs) -> ErrorAuditLog:
    values = {
        "category": "BACKEND",
        "level": "ERROR",
        "source": "svc",
        "message": "something failed",
        "fingerprint": "fp",
        "created_at": datetime.now(UTC),
    }
    values.update(kwargs)
    return ErrorAuditLog(**values)


def test_nullable_tenant_is_platform_only():
    assert ErrorAuditLog.tenant_is_optional("SYSTEM_INIT") is True
    assert ErrorAuditLog.tenant_is_optional("SECURITY") is True
    assert ErrorAuditLog.tenant_is_optional("BACKEND") is False
    assert ErrorAuditLog.tenant_is_optional(None) is False


def test_tenant_row_without_tenant_violates_invariant():
    row = _row(tenant_id=None)
    assert any("NULL tenant_id" in problem for problem in row.validate_invariants())
    with pytest.raises(ValueError, match="NULL tenant_id"):
        row.assert_invariants()


def test_platform_row_without_tenant_is_valid():
    row = _row(category="SYSTEM_INIT", tenant_id=None)
    assert row.validate_invariants() == []
    row.assert_invariants()


def test_user_facing_message_never_exposes_raw_exception_text():
    row = _row(
        message='Traceback (most recent call last)\n  File "app.py", line 1\nRuntimeError: secret',
        exception_type="RuntimeError",
    )
    assert "secret" not in row.user_facing_message
    assert "details in the audit trail" in row.user_facing_message

    generic = _row(message="boom", exception_type="ValueError")
    assert "ValueError" in generic.user_facing_message
    assert generic.user_facing_message != generic.message


def test_to_dict_exposes_safe_message_and_occurrence_metadata():
    row = _row(message="boom", exception_type="ValueError")
    row.id = 1
    data = row.to_dict()
    assert data["message"] == "boom"
    assert data["user_facing_message"] == row.user_facing_message
