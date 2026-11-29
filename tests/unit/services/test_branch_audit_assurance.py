"""Branch audit service — liquidity account provisioning on branch events."""

from __future__ import annotations

import importlib
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from services.gl_account_resolver import GLMappingError


class TestEnsureBranchLiquidityAccount:
    def test_skips_when_parent_missing(self):
        from services.branch_audit_service import ensure_branch_liquidity_account

        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = None
        branch = MagicMock(id=3, tenant_id=1, name="Branch A")
        ensure_branch_liquidity_account(conn, branch, "1110", "cash", "Cashbox", "صندوق")
        assert conn.execute.call_count == 1

    def test_updates_existing_liquidity_account(self):
        from services.branch_audit_service import ensure_branch_liquidity_account

        conn = MagicMock()
        conn.execute.return_value.fetchone.side_effect = [(10,), (55,)]
        branch = MagicMock(id=3, tenant_id=1, name="Branch A")
        ensure_branch_liquidity_account(conn, branch, "1110", "cash", "Cashbox", "صندوق")
        assert conn.execute.call_count == 3

    def test_inserts_new_liquidity_account(self):
        from services.branch_audit_service import ensure_branch_liquidity_account

        conn = MagicMock()
        conn.execute.return_value.fetchone.side_effect = [(10,), None]
        branch = MagicMock(id=4, tenant_id=2, name="Branch B")
        ensure_branch_liquidity_account(conn, branch, "1120", "bank", "Bank", "بنك")
        assert conn.execute.call_count == 3

    def test_tenant_scoped_raw_writes(self):
        from services.branch_audit_service import ensure_branch_liquidity_account

        conn = MagicMock()
        conn.execute.return_value.fetchone.side_effect = [(10,), None]
        branch = MagicMock(id=8, tenant_id=42, name="Scoped")
        ensure_branch_liquidity_account(conn, branch, "CUSTOM-BANK", "bank", "Bank", "بنك")
        for call in conn.execute.call_args_list:
            params = call.args[1] if len(call.args) > 1 else call.kwargs.get("params", {})
            assert params["tenant_id"] == 42
        insert_sql = str(conn.execute.call_args_list[-1].args[0])
        assert "INSERT INTO gl_accounts" in insert_sql
        assert "CUSTOM-BANK-B8" in str(conn.execute.call_args_list[-1].args[1])


def _capture_branch_handlers(mocker):
    handlers = []

    def capture(model, event):
        def decorator(fn):
            handlers.append(fn)
            return fn

        return decorator

    mocker.patch("sqlalchemy.event.listens_for", side_effect=capture)
    import services.branch_audit_service as bas

    importlib.reload(bas)
    bas.register_branch_event_listeners()
    return bas, handlers


def _stub_resolver(bas, mocker, cash="1110", bank="1120"):
    return mocker.patch.object(
        bas,
        "resolve_account_code_on_connection",
        side_effect=[cash, bank],
    )


class TestRegisterBranchEventListeners:
    def test_handler_skips_inactive_branch(self, mocker):
        bas, handlers = _capture_branch_handlers(mocker)
        resolve = _stub_resolver(bas, mocker)
        ensure = mocker.patch.object(bas, "ensure_branch_liquidity_account")
        target = MagicMock(id=1, tenant_id=1, is_active=False)
        for handler in handlers:
            handler(None, MagicMock(), target)
        ensure.assert_not_called()
        resolve.assert_not_called()

    def test_handler_provisions_cash_and_bank(self, mocker):
        bas, handlers = _capture_branch_handlers(mocker)
        ensure = mocker.patch.object(bas, "ensure_branch_liquidity_account")
        resolve = _stub_resolver(bas, mocker, cash="CASH-X", bank="BANK-Y")
        target = MagicMock(id=5, tenant_id=1, is_active=True, name="HQ")
        conn = MagicMock()
        for handler in handlers:
            resolve.side_effect = ["CASH-X", "BANK-Y"]
            handler(None, conn, target)
        assert ensure.call_count == len(handlers) * 2
        ensure.assert_any_call(conn, target, "CASH-X", "cash", "صندوق", "صندوق")
        ensure.assert_any_call(conn, target, "BANK-Y", "bank", "بنك", "بنك")
        assert resolve.call_args_list[0].args == (conn, 1, "CASH")
        assert resolve.call_args_list[0].kwargs == {"branch_id": 5}
        assert resolve.call_args_list[1].args == (conn, 1, "BANK")

    def test_handler_skips_falsy_branch_id(self, mocker):
        bas, handlers = _capture_branch_handlers(mocker)
        resolve = _stub_resolver(bas, mocker)
        ensure = mocker.patch.object(bas, "ensure_branch_liquidity_account")
        target = MagicMock(id=0, tenant_id=1, is_active=True)
        for handler in handlers:
            handler(None, MagicMock(), target)
        ensure.assert_not_called()
        resolve.assert_not_called()

    def test_handler_reraises_on_failure(self, mocker):
        bas, handlers = _capture_branch_handlers(mocker)
        assert handlers, "expected branch event handlers to be registered"
        err = mocker.patch.object(bas.logger, "error")
        _stub_resolver(bas, mocker)
        mocker.patch.object(bas, "ensure_branch_liquidity_account", side_effect=RuntimeError("db fail"))
        target = MagicMock(id=6, tenant_id=1, is_active=True, name="HQ")
        with pytest.raises(RuntimeError, match="db fail"):
            handlers[0](None, MagicMock(), target)
        err.assert_called_once()

    def test_missing_mapping_is_fatal_without_hardcoded_fallback(self, mocker):
        bas, handlers = _capture_branch_handlers(mocker)
        err = mocker.patch.object(bas.logger, "error")
        mocker.patch.object(
            bas,
            "resolve_account_code_on_connection",
            side_effect=GLMappingError(1, "CASH", 9, "No active GL account mapping exists for this concept."),
        )
        ensure = mocker.patch.object(bas, "ensure_branch_liquidity_account")
        target = MagicMock(id=9, tenant_id=1, is_active=True, name="HQ")
        with pytest.raises(GLMappingError, match="No active GL account mapping"):
            handlers[0](None, MagicMock(), target)
        ensure.assert_not_called()
        err.assert_called_once()
        # No legacy code was passed to the write path.
        assert not any("1110" in str(call) or "1120" in str(call) for call in ensure.call_args_list)

    def test_chartless_tenant_is_skipped_without_hardcoded_codes(self, mocker):
        """An unprovisioned tenant must not be given invented drawer codes."""
        bas, handlers = _capture_branch_handlers(mocker)
        resolve = mocker.patch.object(bas, "resolve_account_code_on_connection")
        ensure = mocker.patch.object(bas, "ensure_branch_liquidity_account")
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = None  # no chart rows
        target = MagicMock(id=7, tenant_id=3, is_active=True, name="HQ")
        for handler in handlers:
            handler(None, conn, target)
        resolve.assert_not_called()
        ensure.assert_not_called()

    def test_handler_does_not_query_orm_session(self, mocker):
        """The listener resolves through the connection, never db.session."""
        from models.gl import GLAccountMapping

        bas, handlers = _capture_branch_handlers(mocker)
        ensure = mocker.patch.object(bas, "ensure_branch_liquidity_account")
        mocker.patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True)
        # The listener no longer routes through the GLService/ORM path.
        assert not hasattr(bas, "GLService")

        query = mocker.patch.object(
            GLAccountMapping,
            "query",
            new_callable=mocker.PropertyMock,
            side_effect=AssertionError("ORM query used inside branch flush"),
        )
        conn = MagicMock()

        def _execute(stmt, params=None):
            sql = str(stmt)
            result = MagicMock()
            if "SELECT 1 FROM gl_accounts" in sql:
                result.fetchone.return_value = (1,)
            elif "JOIN gl_accounts p" in sql:
                result.fetchall.return_value = [("CASH-9",)]
            elif "name = :name" in sql:
                result.fetchone.return_value = ("CASH-9",)
            else:
                result.fetchall.return_value = []
                result.fetchone.return_value = None
            return result

        conn.execute.side_effect = _execute
        target = MagicMock(id=9, tenant_id=1, is_active=True, name="HQ")
        for handler in handlers:
            handler(None, conn, target)
        query.assert_not_called()
        assert ensure.call_count == len(handlers) * 2


class TestSameTransactionVisibility:
    def test_configuration_in_same_transaction_is_used(self, app, db_session, sample_tenant, sample_gl_accounts):
        """A chart row written before a Branch in one transaction is visible to the hook."""
        import uuid

        from models import Branch
        from models.gl import GLAccount

        suffix = uuid.uuid4().hex[:6]
        with app.app_context():
            root_code = f"W5B{suffix}"
            root = GLAccount(
                tenant_id=sample_tenant.id,
                code=root_code,
                name=f"Custom cash root {suffix}",
                type="asset",
                is_active=True,
                is_header=True,
            )
            db_session.add(root)
            db_session.flush()
            # A configured cash drawer whose parent is the custom root: the
            # connection-based resolver must derive that root, uncommitted and
            # written earlier in this same transaction.
            db_session.add(
                GLAccount(
                    tenant_id=sample_tenant.id,
                    code=f"{root_code}-DRAWER",
                    name=f"Custom cash drawer {suffix}",
                    type="asset",
                    parent_id=root.id,
                    is_active=True,
                    is_header=False,
                    liquidity_kind="cash",
                    is_default_liquidity=True,
                )
            )
            db_session.flush()

            branch = Branch(
                tenant_id=sample_tenant.id,
                name=f"W5B Branch {suffix}",
                code=f"W5B{suffix}",
                is_active=True,
            )
            db_session.add(branch)
            db_session.flush()  # fires after_insert -> raw SQL read of the pending chart row

            expected = f"{root_code}-B{branch.id}"
            row = db_session.execute(
                text("SELECT code FROM gl_accounts WHERE tenant_id = :t AND code = :c"),
                {"t": sample_tenant.id, "c": expected},
            ).fetchone()
            assert row is not None
            assert row[0] == expected
