"""Fail-closed schema/code compatibility guard (app/bootstrap.py).

A production start must refuse a database whose Alembic revision is not the
head declared by this tree's migrations - the models would query columns the
schema does not have. The guard is deliberately not reachable through the
boot-skip flags, and migration commands stay authorized.
"""

from __future__ import annotations

import pytest
from sqlalchemy.exc import OperationalError

from app import bootstrap as bs

HEAD = "a4b5c6d7e8f9"


@pytest.fixture
def production(app, mocker):
    """A real app context acting as production, with the code head pinned."""
    mocker.patch.object(bs, "_is_production", return_value=True)
    mocker.patch.object(bs, "code_schema_head", return_value=HEAD)
    with app.app_context():
        yield


class TestSchemaRevisionGuard:
    def test_matching_revision_is_accepted(self, production, mocker):
        mocker.patch.object(bs, "_database_schema_revision", return_value=HEAD)
        assert bs.verify_schema_revision() is True

    def test_outdated_revision_is_refused(self, production, mocker):
        mocker.patch.object(bs, "_database_schema_revision", return_value="x1y2z3a4b5c6")
        assert bs.verify_schema_revision() is False

    def test_ahead_revision_is_refused(self, production, mocker):
        mocker.patch.object(bs, "_database_schema_revision", return_value="future_revision")
        assert bs.verify_schema_revision() is False

    def test_missing_alembic_version_is_refused(self, production, mocker):
        mocker.patch.object(bs, "_database_schema_revision", return_value=None)
        assert bs.verify_schema_revision() is False

    def test_connection_failure_is_refused(self, production, mocker):
        mocker.patch.object(
            bs,
            "_database_schema_revision",
            side_effect=OperationalError("SELECT 1", None, Exception("connection refused")),
        )
        assert bs.verify_schema_revision() is False

    def test_boot_skip_flags_do_not_bypass(self, production, mocker, monkeypatch):
        monkeypatch.setenv("SKIP_SYSTEM_INTEGRITY", "1")
        monkeypatch.setenv("SKIP_BOOT_PROVISIONING", "1")
        mocker.patch.object(bs, "_database_schema_revision", return_value="x1y2z3a4b5c6")
        assert bs.verify_schema_revision() is False

    def test_migration_command_is_exempt(self, production, mocker):
        mocker.patch.object(bs, "_is_migration_command", return_value=True)
        mocker.patch.object(bs, "_database_schema_revision", return_value="x1y2z3a4b5c6")
        assert bs.verify_schema_revision() is True

    def test_non_production_is_exempt(self, app, mocker):
        # The test application runs with APP_ENV=testing.
        mocker.patch.object(bs, "code_schema_head", return_value=HEAD)
        mocker.patch.object(bs, "_database_schema_revision", return_value="x1y2z3a4b5c6")
        with app.app_context():
            assert bs.verify_schema_revision() is True

    def test_code_head_is_read_from_the_real_migrations(self, app):
        with app.app_context():
            head = bs.code_schema_head()
        assert head and isinstance(head, str)

    def test_database_revision_is_read_from_the_real_database(self, app):
        # The session app fixture migrates the test database to head, so the
        # two independent readers must agree.
        with app.app_context():
            assert bs._database_schema_revision() == bs.code_schema_head()
