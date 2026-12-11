"""Error-log export format contract: unsupported formats must fail loudly.

Previously any non-JSON format silently produced a TXT download, so a
typo'd or stale ``format=xml`` link delivered the wrong file with a 200.
"""

from unittest.mock import MagicMock, patch

import pytest

from services.logging_core import LoggingCore


def _empty_query():
    query = MagicMock()
    query.filter_by.return_value = query
    query.filter.return_value = query
    query.order_by.return_value = query
    query.all.return_value = []
    return query


def _run(fmt):
    from models.error_audit_log import ErrorAuditLog

    with patch.object(ErrorAuditLog, "query", _empty_query()):
        return LoggingCore.export_error_logs(fmt=fmt)


def test_unsupported_format_raises():
    with pytest.raises(ValueError, match="Unsupported export format"):
        _run("xml")


def test_txt_export_shape():
    payload, mimetype, filename = _run("txt")
    assert mimetype.startswith("text/plain")
    assert filename == "error_audit_logs.txt"
    assert b"Count: 0" in payload


def test_json_export_shape():
    payload, mimetype, filename = _run("json")
    assert mimetype == "application/json"
    assert filename == "error_audit_logs.json"
    assert payload == "[]"
