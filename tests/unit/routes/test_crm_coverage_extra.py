"""Coverage for the CRM route branches the route slice was still missing.

Soft-delete / restore / convert, the bounded query-string coercion, the invalid
status filter and the activity-completion endpoint (JSON and form variants)
are exercised through the real Flask test client. Service and DB boundaries
are mocked; route assertions stay strict (status, redirect target and payload).
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

import pytest

from routes.crm import _bounded_int
from tests.unit.routes.conftest import _chain_query, unauthenticated_client


def _mock_lead(**kwargs):
    lead = MagicMock()
    lead.id = kwargs.get("id", 1)
    lead.tenant_id = kwargs.get("tenant_id", 1)
    lead.name = kwargs.get("name", "Lead A")
    return lead


@contextmanager
def _crm_patches(**kwargs):
    leads = kwargs.get("leads", [])
    with ExitStack() as stack:
        stack.enter_context(patch("routes.crm.render_template", return_value="ok"))
        stack.enter_context(patch("routes.crm.get_active_tenant_id", return_value=kwargs.get("tid", 1)))
        stack.enter_context(patch("routes.crm.CRMLeadService.search_leads", return_value=leads))
        stack.enter_context(patch("models.CRMStage.query", _chain_query(all=kwargs.get("stages", []))))
        stack.enter_context(patch("models.CRMTeam.query", _chain_query(all=kwargs.get("teams", []))))
        stack.enter_context(patch("models.Customer.query", _chain_query(all=kwargs.get("customers", []))))
        stack.enter_context(patch("models.User.query", _chain_query(all=kwargs.get("users", []))))
        stack.enter_context(patch("extensions.limiter.limit", return_value=lambda f: f))
        yield


@pytest.fixture
def crm_client(app_factory, bypass_permission_auth):
    from routes.crm import crm_bp

    app = app_factory(crm_bp)
    return app.test_client()


class TestBoundedIntCoverage:
    """Lines 36-42: empty, malformed and out-of-range query integers."""

    def test_none_and_empty_use_the_default(self):
        assert _bounded_int(None, default=7) == 7
        assert _bounded_int("", default=7) == 7

    def test_malformed_values_use_the_default(self):
        assert _bounded_int("not-an-int", default=7) == 7
        assert _bounded_int(object(), default=7) == 7

    def test_values_are_clamped_to_the_bounds(self):
        assert _bounded_int("50", default=7) == 50
        assert _bounded_int("-4") == 1
        assert _bounded_int("9999999") == 1000000

    def test_leads_list_caps_hostile_ids_and_page_size(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.search_leads") as search,
        ):
            resp = crm_client.get("/crm/leads?stage_id=abc&assigned_user_id=xyz&per_page=99999")
        assert resp.status_code == 200
        filters = search.call_args[0][0]
        assert filters["stage_id"] is None
        assert filters["assigned_user_id"] is None
        assert search.call_args.kwargs["per_page"] == 200

    def test_leads_list_clamps_negative_ids(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.search_leads") as search,
        ):
            resp = crm_client.get("/crm/leads?stage_id=-10&per_page=0")
        assert resp.status_code == 200
        assert search.call_args[0][0]["stage_id"] == 1
        assert search.call_args.kwargs["per_page"] == 1

    def test_unknown_status_is_discarded_but_known_status_survives(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.search_leads") as search,
        ):
            bad = crm_client.get("/crm/leads?status=compromised")
            good = crm_client.get("/crm/leads?status=won")
        assert bad.status_code == 200
        assert good.status_code == 200
        assert search.call_args_list[0][0][0]["status"] == ""
        assert search.call_args_list[1][0][0]["status"] == "won"


class TestCrmSoftDeleteCoverage:
    """Lines 166-174: delete_lead success and ValueError redirect."""

    def test_delete_success_redirects_to_list(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.soft_delete_lead", return_value=None) as delete,
        ):
            resp = crm_client.post("/crm/leads/5/delete", follow_redirects=False)
        assert resp.status_code == 302
        assert "/crm/leads" in resp.location
        delete.assert_called_once()
        assert delete.call_args[0][0] == 5

    def test_delete_value_error_redirects_to_list(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.soft_delete_lead", side_effect=ValueError("foreign lead")),
        ):
            resp = crm_client.post("/crm/leads/9/delete", follow_redirects=False)
        assert resp.status_code == 302
        assert "/crm/leads" in resp.location

    def test_delete_denied_without_crm_manage(self, crm_client, bypass_permission_auth):
        bypass_permission_auth.has_permission.return_value = False
        with (
            _crm_patches(),
            patch("utils.decorators.is_global_owner_user", return_value=False),
            patch("routes.crm.CRMLeadService.soft_delete_lead") as delete,
        ):
            resp = crm_client.post("/crm/leads/5/delete")
        assert resp.status_code == 403
        delete.assert_not_called()


class TestCrmRestoreCoverage:
    """Lines 182-189: restore_lead success and ValueError redirect."""

    def test_restore_success_redirects_to_list(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.restore_lead", return_value=None) as restore,
        ):
            resp = crm_client.post("/crm/leads/5/restore", follow_redirects=False)
        assert resp.status_code == 302
        assert "/crm/leads" in resp.location
        restore.assert_called_once()

    def test_restore_value_error_redirects_to_list(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.restore_lead", side_effect=ValueError("not deleted")),
        ):
            resp = crm_client.post("/crm/leads/7/restore", follow_redirects=False)
        assert resp.status_code == 302
        assert "/crm/leads" in resp.location


class TestCrmConvertCoverage:
    """Lines 197-204: convert_lead success and ValueError redirect to detail."""

    def test_convert_success_redirects_to_detail(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.convert_to_customer", return_value=_mock_lead()) as convert,
        ):
            resp = crm_client.post("/crm/leads/5/convert", follow_redirects=False)
        assert resp.status_code == 302
        assert "/crm/leads/5" in resp.location
        convert.assert_called_once()

    def test_convert_value_error_redirects_to_detail(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.convert_to_customer", side_effect=ValueError("already converted")),
        ):
            resp = crm_client.post("/crm/leads/5/convert", follow_redirects=False)
        assert resp.status_code == 302
        assert "/crm/leads/5" in resp.location

    def test_convert_denied_without_crm_manage(self, crm_client, bypass_permission_auth):
        bypass_permission_auth.has_permission.return_value = False
        with (
            _crm_patches(),
            patch("utils.decorators.is_global_owner_user", return_value=False),
            patch("routes.crm.CRMLeadService.convert_to_customer") as convert,
        ):
            resp = crm_client.post("/crm/leads/5/convert")
        assert resp.status_code == 403
        convert.assert_not_called()


class TestCrmActivityDoneCoverage:
    """Lines 211-222: mark-activity-done, all four response paths."""

    def test_json_success_returns_activity_payload(self, crm_client):
        activity = MagicMock(id=77, lead_id=5)
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.mark_activity_done", return_value=activity) as done,
        ):
            resp = crm_client.post("/crm/api/activities/77/done", json={})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["data"] == {"activity_id": 77, "is_done": True}
        done.assert_called_once()

    def test_form_success_redirects_to_lead_detail(self, crm_client):
        activity = MagicMock(id=78, lead_id=6)
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.mark_activity_done", return_value=activity),
        ):
            resp = crm_client.post("/crm/api/activities/78/done", data={}, follow_redirects=False)
        assert resp.status_code == 302
        assert "/crm/leads/6" in resp.location

    def test_json_value_error_returns_400(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.mark_activity_done", side_effect=ValueError("foreign activity")),
        ):
            resp = crm_client.post("/crm/api/activities/77/done", json={})
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["success"] is False
        assert "foreign activity" in body["message"]

    def test_form_value_error_redirects_to_leads_list(self, crm_client):
        with (
            _crm_patches(),
            patch("routes.crm.CRMLeadService.mark_activity_done", side_effect=ValueError("foreign activity")),
        ):
            resp = crm_client.post("/crm/api/activities/77/done", data={}, follow_redirects=False)
        assert resp.status_code == 302
        assert "/crm/leads" in resp.location

    def test_activity_done_denied_without_crm_manage(self, crm_client, bypass_permission_auth):
        bypass_permission_auth.has_permission.return_value = False
        with (
            _crm_patches(),
            patch("utils.decorators.is_global_owner_user", return_value=False),
            patch("routes.crm.CRMLeadService.mark_activity_done") as done,
        ):
            resp = crm_client.post("/crm/api/activities/77/done", json={})
        assert resp.status_code == 403
        done.assert_not_called()

    def test_unauthenticated_delete_is_rejected(self, crm_client):
        with _crm_patches(), unauthenticated_client(crm_client):
            resp = crm_client.post("/crm/leads/5/delete")
        assert resp.status_code == 401
