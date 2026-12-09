"""The default-tenant repair must not report repairs when no default tenant exists."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from sqlalchemy import Column, Integer, MetaData, String, Table


@contextmanager
def _engine_without_default_tenant():
    def execute(stmt, *args, **kwargs):
        result = MagicMock()
        if "information_schema" in str(stmt):
            result.fetchall.return_value = []
        else:
            result.scalar.return_value = None  # no row with slug='default'
        return result

    conn = MagicMock()
    conn.execute.side_effect = execute
    txn = MagicMock()
    txn.__enter__ = MagicMock(return_value=conn)
    txn.__exit__ = MagicMock(return_value=False)
    engine = MagicMock()
    engine.begin.return_value = txn
    yield engine
