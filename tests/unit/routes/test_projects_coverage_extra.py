"""Coverage for the projects route branches the route slice was still missing.

Archive / restore, the redirect helpers, form-mode timesheet logging, the three
timesheet decisions and member management are exercised through the real Flask
test client with the service boundary mocked. Assertions stay strict on status,
redirect target and JSON payload.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from routes.projects import _detail_redirect, _timesheet_redirect
from tests.unit.routes.conftest import _chain_query


def _mock_project(**kwargs):
    proj = MagicMock()
    proj.id = kwargs.get("id", 1)
    proj.tenant_id = kwargs.get("tenant_id", 1)
    proj.name = kwargs.get("name", "Demo Project")
    return proj


def _mock_timesheet(**kwargs):
    ts = MagicMock()
    ts.id = kwargs.get("id", 5)
    ts.hours = kwargs.get("hours", Decimal("2"))
    ts.status = kwargs.get("status", "logged")
    ts.task = kwargs.get("task")
    return ts


@contextmanager
def _projects_patches(**kwargs):
    project = kwargs.get("project", _mock_project())
    with ExitStack() as stack:
        stack.enter_context(patch("routes.projects.render_template", return_value="ok"))
        stack.enter_context(patch("routes.projects.get_active_tenant_id", return_value=kwargs.get("tid", 1)))
        stack.enter_context(patch("routes.projects.tenant_query", return_value=_chain_query(all=[])))
        stack.enter_context(patch("routes.projects.ProjectService.list_projects", return_value=[project]))
        stack.enter_context(patch("routes.projects.ProjectService.get_project", return_value=project))
        stack.enter_context(patch("routes.projects.ProjectService.active_users_for_tenant", return_value=[]))
        stack.enter_context(patch("routes.projects.ProjectService.stages_for_project", return_value=[]))
        stack.enter_context(patch("routes.projects.ProjectService.tasks_for_project", return_value=[]))
        stack.enter_context(patch("routes.projects.ProjectService.members_for_project", return_value=[]))
        stack.enter_context(patch("routes.projects.ProjectService.timesheets_for_project", return_value=[]))
        stack.enter_context(patch("routes.projects.ProjectService.create_project", return_value=project))
        stack.enter_context(patch("routes.projects.ProjectService.update_project", return_value=project))
        stack.enter_context(patch("routes.projects.ProjectService.archive_project", return_value=None))
        stack.enter_context(patch("routes.projects.ProjectService.restore_project", return_value=None))
        stack.enter_context(patch("routes.projects.ProjectService.create_task", return_value=MagicMock(id=10)))
        stack.enter_context(patch("routes.projects.ProjectService.move_task", return_value=MagicMock(id=10)))
        stack.enter_context(
            patch(
                "routes.projects.ProjectService.log_timesheet",
                return_value=kwargs.get("timesheet", _mock_timesheet()),
            )
        )
        stack.enter_context(
            patch(
                "routes.projects.ProjectService.approve_timesheet",
                return_value=MagicMock(id=5, status="approved"),
            )
        )
        stack.enter_context(
            patch(
                "routes.projects.ProjectService.reject_timesheet",
                return_value=MagicMock(id=5, status="rejected"),
            )
        )
        stack.enter_context(
            patch(
                "routes.projects.ProjectService.correct_timesheet",
                return_value=MagicMock(id=5, status="corrected"),
            )
        )
        stack.enter_context(patch("routes.projects.ProjectService.add_member", return_value=MagicMock(id=3)))
        stack.enter_context(patch("routes.projects.ProjectService.remove_member", return_value=None))
        stack.enter_context(patch("routes.projects.ProjectService.change_member_role", return_value=None))
        stack.enter_context(patch("extensions.limiter.limit", return_value=lambda f: f))
        yield project


@pytest.fixture
def projects_client(app_factory, bypass_permission_auth):
    from routes.projects import projects_bp

    app = app_factory(projects_bp)
    return app.test_client()


class TestRedirectHelpersCoverage:
    """Lines 20-33: both redirect helpers, including their fallback paths."""

    @staticmethod
    def _app(app_factory):
        from routes.projects import projects_bp

        return app_factory(projects_bp)

    def test_detail_redirect_with_integer_id(self, app_factory):
        app = self._app(app_factory)
        with app.test_request_context("/"):
            resp = _detail_redirect(7)
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/7")

    def test_detail_redirect_falls_back_on_bad_id(self, app_factory):
        app = self._app(app_factory)
        with app.test_request_context("/"):
            bad = _detail_redirect("not-an-int")
            none = _detail_redirect(None)
        assert bad.status_code == 302
        assert none.status_code == 302
        assert bad.location.endswith("/projects/")

    def test_timesheet_redirect_prefers_the_tasks_project(self, app_factory):
        app = self._app(app_factory)
        entry = SimpleNamespace(task=SimpleNamespace(project_id=9))
        with app.test_request_context("/"):
            resp = _timesheet_redirect(entry, 3)
        assert resp.location.endswith("/projects/9")

    def test_timesheet_redirect_falls_back_when_task_has_no_integer_project(self, app_factory):
        app = self._app(app_factory)
        entry = SimpleNamespace(task=SimpleNamespace(project_id="hostile"))
        with app.test_request_context("/"):
            resp = _timesheet_redirect(entry, 3)
        assert resp.location.endswith("/projects/3")

    def test_timesheet_redirect_with_no_entry_uses_posted_project(self, app_factory):
        app = self._app(app_factory)
        with app.test_request_context("/"):
            resp = _timesheet_redirect(None, 4)
        assert resp.location.endswith("/projects/4")


class TestEditProjectGenericErrorCoverage:
    """Lines 104-105: a non-validation failure renders the form again."""

    def test_generic_exception_redisplays_form(self, projects_client):
        with (
            _projects_patches(),
            patch("routes.projects.ProjectService.update_project", side_effect=RuntimeError("db down")),
        ):
            resp = projects_client.post("/projects/1/edit", data={"name": "X"})
        assert resp.status_code == 200


class TestArchiveRestoreCoverage:
    """Lines 121-127 and 134-140: archive/restore success and refusal."""

    def test_archive_success_redirects_to_detail(self, projects_client):
        with _projects_patches():
            resp = projects_client.post("/projects/7/archive", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/7")

    def test_archive_validation_error_still_redirects(self, projects_client):
        with (
            _projects_patches(),
            patch("routes.projects.ProjectService.archive_project", side_effect=ValueError("wrong state")),
        ):
            resp = projects_client.post("/projects/7/archive", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/7")

    def test_restore_success_redirects_to_detail(self, projects_client):
        with _projects_patches():
            resp = projects_client.post("/projects/7/restore", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/7")

    def test_restore_validation_error_still_redirects(self, projects_client):
        with (
            _projects_patches(),
            patch("routes.projects.ProjectService.restore_project", side_effect=ValueError("not archived")),
        ):
            resp = projects_client.post("/projects/7/restore", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/7")

    def test_archive_denied_without_project_manage(self, projects_client, bypass_permission_auth):
        bypass_permission_auth.has_permission.return_value = False
        with (
            _projects_patches(),
            patch("utils.decorators.is_global_owner_user", return_value=False),
            patch("routes.projects.ProjectService.archive_project") as archive,
        ):
            resp = projects_client.post("/projects/7/archive")
        assert resp.status_code == 403
        archive.assert_not_called()


class TestTimesheetFormCoverage:
    """Lines 180-190: the modal posts form data, not JSON."""

    def test_form_log_success_flashes_and_redirects(self, projects_client):
        ts = _mock_timesheet(task=SimpleNamespace(project_id=11))
        with _projects_patches(timesheet=ts):
            resp = projects_client.post(
                "/projects/api/log-timesheet",
                data={"task_id": "1", "hours": "3", "project_id": "99"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/11")

    def test_form_log_error_redirects_to_posted_project(self, projects_client):
        with (
            _projects_patches(),
            patch("routes.projects.ProjectService.log_timesheet", side_effect=ValueError("zero hours")),
        ):
            resp = projects_client.post(
                "/projects/api/log-timesheet",
                data={"task_id": "1", "hours": "0", "project_id": "12"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/12")

    def test_json_success_includes_status_when_it_is_a_string(self, projects_client):
        ts = _mock_timesheet(status="approved")
        with _projects_patches(timesheet=ts):
            resp = projects_client.post("/projects/api/log-timesheet", json={"task_id": 1, "hours": "3"})
        assert resp.status_code == 200
        assert resp.get_json()["data"] == {"id": 5, "hours": 2.0, "status": "approved"}


class TestTimesheetDecisionCoverage:
    """Lines 195-227: approve, reject and correct through the shared helper."""

    def test_approve_success(self, projects_client):
        with _projects_patches():
            resp = projects_client.post("/projects/api/timesheet/5/approve", json={})
        assert resp.status_code == 200
        assert resp.get_json()["data"] == {"id": 5, "status": "approved"}

    def test_reject_success(self, projects_client):
        with _projects_patches():
            resp = projects_client.post("/projects/api/timesheet/5/reject", json={})
        assert resp.status_code == 200
        assert resp.get_json()["data"] == {"id": 5, "status": "rejected"}

    def test_correct_success_uses_form_data(self, projects_client):
        with (
            _projects_patches(),
            patch(
                "routes.projects.ProjectService.correct_timesheet",
                return_value=MagicMock(id=5, status="corrected"),
            ) as correct,
        ):
            resp = projects_client.post(
                "/projects/api/timesheet/5/correct",
                data={"hours": "4", "reason": "typo"},
                follow_redirects=False,
            )
        assert resp.status_code == 200
        assert resp.get_json()["data"]["status"] == "corrected"
        assert correct.call_args[0][1]["hours"] == "4"

    def test_decision_validation_error_returns_400(self, projects_client):
        with (
            _projects_patches(),
            patch("routes.projects.ProjectService.approve_timesheet", side_effect=ValueError("wrong state")),
        ):
            resp = projects_client.post("/projects/api/timesheet/5/approve", json={})
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    def test_approve_denied_without_project_manage(self, projects_client, bypass_permission_auth):
        bypass_permission_auth.has_permission.return_value = False
        with (
            _projects_patches(),
            patch("utils.decorators.is_global_owner_user", return_value=False),
            patch("routes.projects.ProjectService.approve_timesheet") as approve,
        ):
            resp = projects_client.post("/projects/api/timesheet/5/approve", json={})
        assert resp.status_code == 403
        approve.assert_not_called()


class TestMemberMutationCoverage:
    """Lines 263-282: remove member and change role, success and refusal."""

    def test_remove_member_success(self, projects_client):
        with (
            _projects_patches(),
            patch("routes.projects.ProjectService.remove_member", return_value=None) as remove,
        ):
            resp = projects_client.post("/projects/1/members/3/remove", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/1")
        remove.assert_called_once()

    def test_remove_member_validation_error(self, projects_client):
        with (
            _projects_patches(),
            patch("routes.projects.ProjectService.remove_member", side_effect=ValueError("last owner")),
        ):
            resp = projects_client.post("/projects/1/members/3/remove", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/1")

    def test_change_member_role_success(self, projects_client):
        with (
            _projects_patches(),
            patch("routes.projects.ProjectService.change_member_role", return_value=None) as change,
        ):
            resp = projects_client.post(
                "/projects/1/members/3/role",
                data={"role": "lead"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/1")
        assert change.call_args[0][2] == "lead"

    def test_change_member_role_validation_error(self, projects_client):
        with (
            _projects_patches(),
            patch("routes.projects.ProjectService.change_member_role", side_effect=ValueError("bad role")),
        ):
            resp = projects_client.post(
                "/projects/1/members/3/role",
                data={"role": "unknown"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        assert resp.location.endswith("/projects/1")
