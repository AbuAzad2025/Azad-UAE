"""Owner IP whitelist enforcement + one-time API key display.

The whitelist column existed with a management page but no guard ever
read it, so the gate was decorative. owner_required/owner_only now
enforce it (management endpoints exempt so a bad list stays repairable).
API keys were only ever shown masked — including at creation — which
made freshly generated keys unrecoverable; creation now flashes the
full key exactly once.
"""

import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from utils.decorators import _owner_ip_allowed


def _ctx(app, remote):
    return app.test_request_context("/", environ_base={"REMOTE_ADDR": remote})


def _fake_settings(raw):
    return SimpleNamespace(owner_whitelist_ips=raw)


class TestOwnerIpAllowed:
    @pytest.mark.parametrize(
        "raw,remote,expected",
        [
            (None, "203.0.113.9", True),
            ("", "203.0.113.9", True),
            ("[]", "203.0.113.9", True),
            ([{"ip": "203.0.113.9"}], "203.0.113.9", True),
            ([{"ip": "10.9.9.9"}], "203.0.113.9", False),
            ('[{"ip": "203.0.113.9"}]', "203.0.113.9", True),
            ('[{"ip": "10.9.9.9"}]', "203.0.113.9", False),
            ("not json", "203.0.113.9", True),
        ],
    )
    def test_gate_logic(self, app, raw, remote, expected):
        with (
            _ctx(app, remote),
            patch(
                "models.system_settings.SystemSettings.get_current",
                return_value=_fake_settings(raw),
            ),
        ):
            assert _owner_ip_allowed() is expected


@pytest.fixture
def _whitelist_row(db_session):
    from models.system_settings import SystemSettings

    row = SystemSettings.get_current()
    original = row.owner_whitelist_ips
    yield row
    row.owner_whitelist_ips = original
    db_session.commit()


def test_unlisted_ip_blocked_from_dashboard_but_not_whitelist_page(owner_client, _whitelist_row, db_session):
    _whitelist_row.owner_whitelist_ips = '[{"ip": "10.9.9.9", "description": "office"}]'
    db_session.commit()
    assert owner_client.get("/owner/dashboard").status_code == 404
    assert owner_client.get("/owner/ip-whitelist").status_code == 200


def test_listed_ip_passes_the_gate(owner_client, _whitelist_row, db_session):
    _whitelist_row.owner_whitelist_ips = '[{"ip": "10.9.9.9"}]'
    db_session.commit()
    resp = owner_client.get("/owner/dashboard", environ_base={"REMOTE_ADDR": "10.9.9.9"})
    assert resp.status_code == 200


def test_api_key_shown_once_at_creation_then_masked(owner_client, db_session):
    from models.api_key import APIKey

    resp = owner_client.post(
        "/owner/api-keys",
        data={"name": "tour-once-key", "service": "api", "scope": "read"},
        follow_redirects=True,
    )
    body = resp.get_data(as_text=True)
    match = re.search(r"API Key:\s*(\S+)\s+—", body)
    assert match, "full key must be flashed exactly once at creation"
    full_key = match.group(1)
    assert len(full_key) >= 16
    try:
        listing = owner_client.get("/owner/api-keys").get_data(as_text=True)
        assert full_key not in listing, "full key must never render in the listing"
    finally:
        row = db_session.query(APIKey).filter_by(name="tour-once-key").first()
        if row:
            db_session.delete(row)
            db_session.commit()
