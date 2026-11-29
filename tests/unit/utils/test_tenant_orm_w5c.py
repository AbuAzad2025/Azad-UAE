"""Wave 5C — fail-closed tenant resolution and Session.get (F-07).

A scoped request with no resolvable tenant must raise ``TenantIsolationError``
instead of silently injecting ``tenant_id < 0``. A cross-tenant ``Session.get``
must raise instead of returning ``None`` (which callers read as "not found").
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import utils.tenant_orm as torm
from utils.tenant_orm import TenantIsolationError


@pytest.fixture(autouse=True)
def _restore_session_get():
    original_get = torm.Session.get
    original_flag = torm._SESSION_GET_PATCHED
    yield
    torm.Session.get = original_get
    torm._SESSION_GET_PATCHED = original_flag


@pytest.fixture(autouse=True)
def _branch_mapping_stub(mocker):
    """The branch after_insert listener needs GL mapping rows the unit fixtures
    do not provide; keep it from blocking the tenant-isolation tests."""
    mocker.patch(
        "services.branch_audit_service.resolve_account_code_on_connection",
        side_effect=lambda _connection, _tenant_id, concept_code, branch_id=None: (
            "1110" if concept_code == "CASH" else "1120"
        ),
    )


class TestScopedTenantResolution:
    def test_missing_tenant_raises_on_select(self, mocker):
        mocker.patch("utils.tenant_orm.tenant_scope_enabled", return_value=True)
        mocker.patch("utils.tenant_orm._active_tenant_for_orm", return_value=None)
        mocker.patch("utils.tenant_orm._discover_tenant_models", return_value=[])
        mocker.patch("utils.tenanting.is_platform_owner", return_value=False)
        state = MagicMock(is_select=True, execution_options={}, statement=MagicMock())

        with pytest.raises(TenantIsolationError, match="No active tenant could be resolved"):
            torm._inject_tenant_criteria(state)

        state.statement.options.assert_not_called()
        assert getattr(torm._RESOLVING_ACTIVE_TENANT, "value", False) is False

    def test_platform_owner_without_tenant_keeps_show_all_criteria(self, mocker):
        mocker.patch("utils.tenant_orm.tenant_scope_enabled", return_value=True)
        mocker.patch("utils.tenant_orm._active_tenant_for_orm", return_value=None)
        mocker.patch("utils.tenant_orm._discover_tenant_models", return_value=[MagicMock()])
        mocker.patch("utils.tenanting.is_platform_owner", return_value=True)
        original_statement = MagicMock()
        original_statement.options.return_value = "patched"
        state = MagicMock(is_select=True, execution_options={}, statement=original_statement)

        torm._inject_tenant_criteria(state)

        assert state.statement == "patched"
        assert getattr(torm._RESOLVING_ACTIVE_TENANT, "value", False) is False


class TestSessionGetFailsClosed:
    @staticmethod
    def _install_patch(mocker, *, result, validate=True, tid=5):
        torm._SESSION_GET_PATCHED = False
        original = mocker.Mock(return_value=result)
        mocker.patch.object(torm.Session, "get", original)
        mocker.patch("utils.tenant_orm.tenant_scope_enabled", return_value=True)
        mocker.patch("utils.tenant_orm._validate_instance_tenant", return_value=validate)
        mocker.patch("utils.tenant_orm._active_tenant_for_orm", return_value=tid)
        torm._patch_session_get()
        return original

    def test_missing_tenant_on_mismatch_raises(self, mocker):
        self._install_patch(mocker, result=SimpleNamespace(tenant_id=99, id=1), validate=False, tid=None)
        mocker.patch("utils.tenanting.is_platform_owner", return_value=False)

        with pytest.raises(TenantIsolationError, match="No active tenant could be resolved"):
            torm.Session.get(mocker.Mock(), type("Branch", (), {}), 1)

    def test_cross_tenant_identity_map_hit_raises(self, mocker):
        original = self._install_patch(mocker, result=SimpleNamespace(tenant_id=99, id=1), validate=False)
        entity = type("Branch", (), {})

        with pytest.raises(TenantIsolationError) as exc:
            torm.Session.get(mocker.Mock(), entity, 1)

        message = str(exc.value)
        assert "Cross-tenant Session.get blocked" in message
        assert "99" in message and "5" in message
        original.assert_called_once()

    def test_scoped_miss_probes_unscoped_and_raises_on_foreign_row(self, mocker):
        foreign = SimpleNamespace(tenant_id=99, id=1)
        original = mocker.Mock(side_effect=[None, foreign])
        torm._SESSION_GET_PATCHED = False
        mocker.patch.object(torm.Session, "get", original)
        mocker.patch("utils.tenant_orm.tenant_scope_enabled", return_value=True)
        mocker.patch("utils.tenant_orm._active_tenant_for_orm", return_value=5)
        torm._patch_session_get()
        session = mocker.Mock()

        with pytest.raises(TenantIsolationError, match="Cross-tenant Session.get blocked"):
            torm.Session.get(session, type("Branch", (), {}), 1)

        assert original.call_count == 2
        assert original.call_args.kwargs["execution_options"]["skip_tenant_scope"] is True
        session.expunge.assert_called_once_with(foreign)

    def test_not_found_returns_none_and_does_not_raise(self, mocker):
        self._install_patch(mocker, result=None)

        assert torm.Session.get(mocker.Mock(), type("Branch", (), {}), 1) is None

    def test_skip_scope_option_still_bypasses_the_guard(self, mocker):
        obj = SimpleNamespace(tenant_id=99, id=1)
        original = self._install_patch(mocker, result=obj, validate=False)

        assert (
            torm.Session.get(mocker.Mock(), type("Branch", (), {}), 1, execution_options={"skip_tenant_scope": True})
            is obj
        )
        original.assert_called_once()

    def test_exempt_model_still_bypasses_the_guard(self, mocker):
        obj = SimpleNamespace(tenant_id=99, id=1)
        self._install_patch(mocker, result=obj, validate=False)

        assert torm.Session.get(mocker.Mock(), type("User", (), {}), 1) is obj


class TestRealCrossTenantGet:
    def test_session_get_against_another_tenants_row_raises(self, app, db_session, sample_sale, mocker):
        from flask import g

        from models import Sale

        with app.test_request_context("/"):
            g.skip_tenant_scope = False
            g.active_tenant_id = sample_sale.tenant_id + 1000
            mocker.patch.object(torm, "request", MagicMock(endpoint="sales.index", blueprint="sales"))
            with pytest.raises(TenantIsolationError, match="Cross-tenant Session.get blocked"):
                db_session.get(Sale, sample_sale.id)
