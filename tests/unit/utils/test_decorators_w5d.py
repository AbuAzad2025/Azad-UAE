"""api_key_required — usage tracking must never own a commit boundary (W5-D)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

from flask import g
from sqlalchemy.orm import Session

from extensions import db
from utils.decorators import api_key_required


def _make_key(sample_tenant):
    from models.api_key import APIKey

    suffix = uuid.uuid4().hex[:10]
    # External key usage is an enterprise entitlement (enable_api).
    sample_tenant.enable_api = True
    db.session.flush()
    row = APIKey(
        name=f"w5d-{suffix}",
        key=f"K-{suffix}",
        secret=f"S-{suffix}",
        service="pos-sync",
        scope="write",
        is_active=True,
        tenant_id=sample_tenant.id,
        created_by=None,
    )
    db.session.add(row)
    db.session.flush()
    return row


def _invoke(app, mocker, view, row):
    mocker.patch("utils.tenanting.get_tenant_status", return_value={"ok": True})
    with app.test_request_context(
        "/__w5d_probe__",
        headers={"X-API-Key": row.key, "X-API-Secret": row.secret},
    ):
        return view()


class TestApiKeyUsageTracking:
    def test_no_commit_or_boundary_before_route_and_counter_once(self, app, db_session, sample_tenant, mocker):
        row = _make_key(sample_tenant)
        before = row.usage_count or 0
        boundary = mocker.patch(
            "utils.db_safety.atomic_transaction",
            side_effect=AssertionError("decorator must not own a boundary"),
        )
        commit_spy = mocker.spy(Session, "commit")
        seen = {}

        @api_key_required(scope="write")
        def view():
            seen["tenant"] = g.active_tenant_id
            return "ok"

        assert _invoke(app, mocker, view, row) == "ok"
        assert seen["tenant"] == sample_tenant.id
        boundary.assert_not_called()
        commit_spy.assert_not_called()

        # The increment is flushed into the caller's transaction, not committed
        # by the decorator: it is visible without any commit and lands once.
        db.session.flush()
        assert (row.usage_count or 0) == before + 1
        assert row.last_used is not None

    def test_savepoint_released_without_ending_outer_transaction(self, app, db_session, sample_tenant, mocker):
        row = _make_key(sample_tenant)
        savepoint_spy = mocker.spy(Session, "begin_nested")

        @api_key_required(scope="write")
        def view():
            assert db.session().in_transaction()
            return "ok"

        assert _invoke(app, mocker, view, row) == "ok"
        assert savepoint_spy.call_count == 1
        assert db.session().in_transaction()

    def test_flush_failure_warns_with_key_id_and_does_not_hide_route(
        self, app, db_session, sample_tenant, mocker, caplog
    ):
        row = _make_key(sample_tenant)
        before = row.usage_count or 0
        commit_spy = mocker.spy(Session, "commit")

        @api_key_required(scope="write")
        def view():
            return "route-ran"

        with (
            caplog.at_level("WARNING", logger="utils.decorators"),
            patch("extensions.db.session.flush", side_effect=RuntimeError("flush exploded")),
        ):
            assert _invoke(app, mocker, view, row) == "route-ran"

        commit_spy.assert_not_called()
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= 30 and "api_key_id" in r.getMessage()]
        assert warnings
        assert any(str(row.id) in message for message in warnings)

        # The failed in-memory increment was expired, so a retry counts once,
        # not twice, when the caller finally commits.
        assert _invoke(app, mocker, view, row) == "route-ran"
        db.session.flush()
        assert (row.usage_count or 0) == before + 1
