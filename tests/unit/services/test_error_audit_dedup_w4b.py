"""Wave 4B — atomic error dedup, attribution, bounded history, delivery status."""

from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

from sqlalchemy import text

from extensions import db
from services.error_audit_service import ErrorAuditDelivery, ErrorAuditService


def _token() -> str:
    # Short hyphenated chunks: the sanitizer redacts 20+ consecutive
    # alphanumerics as a possible base64 secret.
    return f"w4b-{uuid.uuid4().hex[:8]}-{uuid.uuid4().hex[:8]}"


def _fingerprint(message: str, category: str = "W4B", exc_type: str = "", endpoint: str = "") -> str:
    return ErrorAuditService._make_fingerprint(category, exc_type, "svc", endpoint, message)


def _rows(fingerprint: str):
    with db.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, occurrence_count, user_id, tenant_id, username, request_data "
                "FROM error_audit_logs WHERE fingerprint = :fp"
            ),
            {"fp": fingerprint},
        ).fetchall()
        conn.commit()
    return rows


def _cleanup(fingerprint: str) -> None:
    with db.engine.connect() as conn:
        conn.execute(text("DELETE FROM error_audit_logs WHERE fingerprint = :fp"), {"fp": fingerprint})
        conn.commit()


def _rows_by_stack_fragment(fragment: str):
    with db.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT id, message, stack_trace FROM error_audit_logs WHERE stack_trace LIKE :fragment"),
            {"fragment": f"%{fragment}%"},
        ).fetchall()
        conn.commit()
    return rows


def _cleanup_by_stack_fragment(fragment: str) -> None:
    with db.engine.connect() as conn:
        conn.execute(
            text("DELETE FROM error_audit_logs WHERE stack_trace LIKE :fragment"),
            {"fragment": f"%{fragment}%"},
        )
        conn.commit()


def test_concurrent_reporters_collapse_to_one_row(app, db_session):
    """The advisory-locked find/bump/insert is one decision under concurrency."""
    token = _token()
    fp = _fingerprint(f"w4b crash {token}")

    def report(_index: int) -> int | None:
        with app.app_context():
            return ErrorAuditService.log(f"w4b crash {token}", category="W4B", source="svc")

    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(report, range(6)))

        rows = _rows(fp)
        assert len(rows) == 1, f"expected one dedup row, got {len(rows)}"
        assert set(ids) == {rows[0][0]}, "every reporter must receive the single persisted id"
        assert rows[0][1] == 6, "every occurrence must be counted"
    finally:
        _cleanup(fp)


def test_attribution_is_preserved_by_later_reporters(app, db_session, sample_user):
    """A second reporter cannot overwrite the first reporter's tenant/user."""
    token = _token()
    fp = _fingerprint(f"w4b attribution {token}", endpoint="/w4b")
    first = MagicMock(is_authenticated=True)
    first.get_id.return_value = str(sample_user.id)
    first.tenant_id = sample_user.tenant_id
    first.username = "first-reporter"
    second = MagicMock(is_authenticated=True)
    second.get_id.return_value = "1"  # deterministic FK-anchor user
    second.tenant_id = 1  # deterministic FK-anchor tenant
    second.username = "second-reporter"

    try:
        with app.test_request_context("/w4b"):
            with patch("services.error_audit_service.current_user", first):
                row_id = ErrorAuditService.log(f"w4b attribution {token}", category="W4B", source="svc")
            with patch("services.error_audit_service.current_user", second):
                bumped_id = ErrorAuditService.log(f"w4b attribution {token}", category="W4B", source="svc")
        assert row_id == bumped_id

        rows = _rows(fp)
        assert len(rows) == 1
        _id, count, user_id, tenant_id, username, _data = rows[0]
        assert count == 2
        assert user_id == sample_user.id
        assert tenant_id == sample_user.tenant_id
        assert username == "first-reporter"
    finally:
        _cleanup(fp)


def test_bump_failure_is_never_reported_as_success(app, db_session, mocker):
    """A failed bump plus a failed insert returns a failed delivery, not an id."""
    mocker.patch.object(ErrorAuditService, "_find_duplicate", return_value=123)
    mocker.patch.object(ErrorAuditService, "_bump_duplicate", return_value=False)
    mocker.patch("services.error_audit_service.db.engine.connect", side_effect=RuntimeError("db down"))

    delivery = ErrorAuditService.log_with_status("w4b bump failure", category="W4B", source="svc")
    assert isinstance(delivery, ErrorAuditDelivery)
    assert delivery.log_id is None
    assert delivery.status == "failed"
    assert delivery.detail
    assert ErrorAuditService.log("w4b bump failure", category="W4B", source="svc") is None


def test_occurrence_history_has_explicit_overflow_counter(app, db_session):
    """Older occurrences are not silently discarded; overflow is counted."""
    token = _token()
    try:
        for index in range(22):
            ErrorAuditService._persist(
                f"w4b history {token}",
                category="W4B",
                level="ERROR",
                source="svc",
                url=f"https://w4b.local/{index}",
            )
        with db.engine.connect() as conn:
            stored = conn.execute(
                text(
                    "SELECT occurrence_count, request_data FROM error_audit_logs "
                    "WHERE request_data::text LIKE :fragment"
                ),
                {"fragment": f"%w4b history {token}%"},
            ).fetchone()
            conn.commit()
        assert stored[0] == 22
        data = stored[1] if isinstance(stored[1], dict) else json.loads(stored[1])
        assert len(data["occurrences"]) == 20
        assert data["occurrence_overflow"] == 2
        urls = [item["url"] for item in data["occurrences"]]
        assert urls[0].endswith("/2"), "oldest retained entry must be the third occurrence"
        assert urls[-1].endswith("/21"), "newest retained entry must be the last occurrence"
    finally:
        with db.engine.connect() as conn:
            conn.execute(
                text("DELETE FROM error_audit_logs WHERE request_data::text LIKE :fragment"),
                {"fragment": f"%w4b history {token}%"},
            )
            conn.commit()


def test_delivery_status_success(app, db_session):
    token = _token()
    fp = _fingerprint(f"w4b ok {token}")
    try:
        delivery = ErrorAuditService.log_with_status(f"w4b ok {token}", category="W4B", source="svc")
        assert delivery.log_id is not None
        assert delivery.status == "persisted"
        again = ErrorAuditService.log_with_status(f"w4b ok {token}", category="W4B", source="svc")
        assert again.log_id == delivery.log_id
        assert again.status == "deduplicated"
    finally:
        _cleanup(fp)


def test_exception_text_is_not_a_user_facing_message(app, db_session):
    """Raw exception text lives in the trace, not in the rendered message."""
    secret = f"w4b-secret-{uuid.uuid4().hex}"
    try:
        error = RuntimeError(secret)
        ErrorAuditService.log_exception(error, category="W4B", source="svc")
        rows = _rows_by_stack_fragment(secret)
        assert len(rows) == 1
        assert secret not in rows[0][1]
        assert "details in stack trace" in rows[0][1]
        assert secret in rows[0][2]
    finally:
        _cleanup_by_stack_fragment(secret)


def test_append_occurrence_counts_pre_existing_overflow():
    data = {"occurrences": [{"n": n} for n in range(25)], "occurrence_overflow": 7}
    result = ErrorAuditService._append_occurrence(data, {"n": 25})
    assert len(result["occurrences"]) == 20
    assert result["occurrence_overflow"] == 13
    assert result["occurrences"][-1] == {"n": 25}


def test_no_sleep_import_on_request_path():
    import services.error_audit_service as eas

    assert not hasattr(eas, "sleep")
    assert isinstance(ErrorAuditDelivery(1, "persisted"), tuple)
