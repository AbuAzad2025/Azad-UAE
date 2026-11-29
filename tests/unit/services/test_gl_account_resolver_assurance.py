from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from config import Config
from models._constants import GL_CONCEPT_BANK, GL_CONCEPT_CASH
from services.gl_account_resolver import (
    GLMappingError,
    _find_active_mapping,
    _normalize_concept_code,
    _one_or_error,
    _raise_missing_or_inactive_mapping,
    _validated_account,
    is_dynamic_gl_mapping_enabled,
    resolve_account_code_on_connection,
    resolve_gl_account,
)


class TestFeatureFlag:
    def test_enabled_from_dict_config(self):
        assert is_dynamic_gl_mapping_enabled({"ENABLE_DYNAMIC_GL_MAPPING": True}) is True
        assert is_dynamic_gl_mapping_enabled({"ENABLE_DYNAMIC_GL_MAPPING": False}) is False

    def test_enabled_from_object_config(self):
        cfg = SimpleNamespace(ENABLE_DYNAMIC_GL_MAPPING=True)
        assert is_dynamic_gl_mapping_enabled(cfg) is True

    def test_enabled_from_app_context(self, app, monkeypatch):
        with app.app_context():
            monkeypatch.setitem(app.config, "ENABLE_DYNAMIC_GL_MAPPING", True)
            assert is_dynamic_gl_mapping_enabled() is True

    def test_enabled_fallback_to_config_class(self, mocker):
        mocker.patch("services.gl_account_resolver.has_app_context", return_value=False)
        prev = Config.ENABLE_DYNAMIC_GL_MAPPING
        try:
            Config.ENABLE_DYNAMIC_GL_MAPPING = False
            assert is_dynamic_gl_mapping_enabled() is False
        finally:
            Config.ENABLE_DYNAMIC_GL_MAPPING = prev

    def test_resolve_returns_none_when_disabled(self, app):
        with app.app_context():
            app.config["ENABLE_DYNAMIC_GL_MAPPING"] = False
            assert resolve_gl_account(1, GL_CONCEPT_CASH) is None


class TestGLMappingError:
    def test_message_and_init(self):
        err = GLMappingError(
            tenant_id=1,
            concept_code="CASH",
            branch_id=2,
            issue="test issue",
        )
        assert "tenant_id=1" in str(err)
        assert err.message.endswith("test issue")


class TestNormalizeConcept:
    def test_unknown_concept_raises(self):
        with pytest.raises(GLMappingError, match="Unknown GL concept"):
            _normalize_concept_code(1, "NOT_VALID", None)

    def test_strips_and_uppercases(self):
        assert _normalize_concept_code(1, " cash ", None) == "CASH"


class TestOneOrError:
    def test_duplicate_mappings_raises(self):
        mappings = [MagicMock(), MagicMock()]
        with pytest.raises(GLMappingError, match="Duplicate"):
            _one_or_error(mappings, 1, "CASH", 2, "branch override")

    def test_empty_returns_none(self):
        assert _one_or_error([], 1, "CASH", None, "tenant default") is None

    def test_single_returns_mapping(self):
        mapping = MagicMock()
        assert _one_or_error([mapping], 1, "CASH", None, "tenant default") is mapping


class TestFindActiveMapping:
    def test_prefers_branch_override(self, mocker):
        branch_mapping = MagicMock()
        one = mocker.patch(
            "services.gl_account_resolver._one_or_error",
            side_effect=[branch_mapping, None],
        )
        result = _find_active_mapping(1, "CASH", branch_id=5)
        assert result is branch_mapping
        assert one.call_count == 1

    def test_falls_back_to_tenant_default(self, mocker):
        default_mapping = MagicMock()
        one = mocker.patch(
            "services.gl_account_resolver._one_or_error",
            side_effect=[None, default_mapping],
        )
        result = _find_active_mapping(1, "CASH", branch_id=5)
        assert result is default_mapping
        assert one.call_count == 2


class TestRaiseMissingOrInactive:
    @staticmethod
    def _inactive_mapping(db_session, sample_tenant, sample_branch, branch_id):
        from models._constants import GL_CONCEPT_CASH
        from models.gl import GLAccount, GLAccountMapping

        account = GLAccount.query.filter_by(tenant_id=sample_tenant.id, code="1111").first()
        if account is None:
            account = GLAccount(
                tenant_id=sample_tenant.id,
                code="1111",
                name="Cash",
                type="asset",
                is_active=True,
            )
            db_session.add(account)
            db_session.flush()
        mapping = GLAccountMapping(
            tenant_id=sample_tenant.id,
            concept_code=GL_CONCEPT_CASH,
            gl_account_id=account.id,
            branch_id=branch_id,
            is_active=False,
        )
        db_session.add(mapping)
        db_session.commit()
        return GL_CONCEPT_CASH

    def test_inactive_branch_override(self, app, db_session, sample_tenant, sample_branch, sample_gl_accounts):
        from models._constants import GL_CONCEPT_CASH

        with app.app_context():
            self._inactive_mapping(db_session, sample_tenant, sample_branch, sample_branch.id)
            with pytest.raises(GLMappingError, match="Branch override mapping exists but is inactive"):
                _raise_missing_or_inactive_mapping(sample_tenant.id, GL_CONCEPT_CASH, sample_branch.id)

    def test_inactive_tenant_default(self, app, db_session, sample_tenant, sample_gl_accounts):
        from models._constants import GL_CONCEPT_CASH

        with app.app_context():
            self._inactive_mapping(db_session, sample_tenant, None, None)
            with pytest.raises(GLMappingError, match="Tenant-level mapping exists but is inactive"):
                _raise_missing_or_inactive_mapping(sample_tenant.id, GL_CONCEPT_CASH, None)

    def test_no_mapping_raises(self, app, sample_tenant):
        with app.app_context(), pytest.raises(GLMappingError, match="No active GL account mapping"):
            _raise_missing_or_inactive_mapping(sample_tenant.id, "CASH", None)


class TestValidatedAccount:
    """``_validated_account`` must load branch/account explicitly, never lazily.

    The mapping object now carries only foreign keys; the related rows are
    fetched with primary-key lookups so no relationship attribute is ever
    touched (a lazy load during a flush is unsafe).
    """

    @staticmethod
    def _mapping(**kwargs):
        defaults = {"branch_id": None, "gl_account_id": 10}
        defaults.update(kwargs)
        return SimpleNamespace(**defaults)

    @staticmethod
    def _account(**kwargs):
        defaults = {"tenant_id": 1, "is_active": True, "is_header": False}
        defaults.update(kwargs)
        return SimpleNamespace(**defaults)

    def test_missing_branch_raises(self, mocker):
        load = mocker.patch("services.gl_account_resolver._get_related", side_effect=[None])
        mapping = self._mapping(branch_id=2)
        with pytest.raises(GLMappingError, match="missing branch"):
            _validated_account(mapping, 1, "CASH", 2)
        assert load.call_count == 1

    def test_branch_wrong_tenant_raises(self, mocker):
        mocker.patch(
            "services.gl_account_resolver._get_related",
            side_effect=[SimpleNamespace(tenant_id=99)],
        )
        mapping = self._mapping(branch_id=2)
        with pytest.raises(GLMappingError, match="different tenant"):
            _validated_account(mapping, 1, "CASH", 2)

    def test_missing_account_raises(self, mocker):
        mocker.patch("services.gl_account_resolver._get_related", side_effect=[None])
        mapping = self._mapping(gl_account_id=404)
        with pytest.raises(GLMappingError, match="does not exist"):
            _validated_account(mapping, 1, "CASH", None)

    def test_account_wrong_tenant_raises(self, mocker):
        mocker.patch(
            "services.gl_account_resolver._get_related",
            side_effect=[self._account(tenant_id=99)],
        )
        mapping = self._mapping()
        with pytest.raises(GLMappingError, match="belongs to a different tenant"):
            _validated_account(mapping, 1, "CASH", None)

    def test_inactive_account_raises(self, mocker):
        mocker.patch(
            "services.gl_account_resolver._get_related",
            side_effect=[self._account(is_active=False)],
        )
        mapping = self._mapping()
        with pytest.raises(GLMappingError, match="inactive"):
            _validated_account(mapping, 1, "CASH", None)

    def test_header_account_raises(self, mocker):
        mocker.patch(
            "services.gl_account_resolver._get_related",
            side_effect=[self._account(is_header=True)],
        )
        mapping = self._mapping()
        with pytest.raises(GLMappingError, match="header"):
            _validated_account(mapping, 1, "CASH", None)

    def test_valid_account_returns(self, mocker):
        account = self._account()
        mocker.patch("services.gl_account_resolver._get_related", side_effect=[account])
        mapping = self._mapping()
        assert _validated_account(mapping, 1, "CASH", None) is account

    def test_no_lazy_relationship_attribute_is_read(self, mocker):
        # A mapping that raises on any relationship access proves validation
        # only follows the foreign keys and explicit loads.
        class _StrictMapping:
            branch_id = None
            gl_account_id = 10

            @property
            def branch(self):
                raise AssertionError("lazy branch relationship accessed")

            @property
            def gl_account(self):
                raise AssertionError("lazy gl_account relationship accessed")

        mocker.patch(
            "services.gl_account_resolver._get_related",
            side_effect=[self._account()],
        )
        assert _validated_account(_StrictMapping(), 1, "CASH", None).tenant_id == 1


class _FakeConnection:
    """Minimal connection stub for the liquidity chart resolution path."""

    def __init__(self, parent_codes=(), root_code=None):
        self.parent_codes = list(parent_codes)
        self.root_code = root_code
        self.executed = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.executed.append((sql, params or {}))
        result = MagicMock()
        if "JOIN gl_accounts p" in sql:
            result.fetchall.return_value = [(code,) for code in self.parent_codes]
        elif "name = :name" in sql:
            result.fetchone.return_value = (self.root_code,) if self.root_code else None
        else:
            result.fetchall.return_value = []
            result.fetchone.return_value = None
        return result


class TestResolveAccountCodeOnConnection:
    """Raw-SQL resolution sees pending rows and never touches the ORM session."""

    def test_resolves_configured_root(self, app, mocker):
        mocker.patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True)
        conn = _FakeConnection(root_code="CASH-ROOT")
        with app.app_context():
            assert resolve_account_code_on_connection(conn, 1, GL_CONCEPT_CASH) == "CASH-ROOT"

    def test_existing_liquidity_parent_wins(self, app, mocker):
        mocker.patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True)
        conn = _FakeConnection(parent_codes=["CUSTOM-CASH"], root_code="1110")
        with app.app_context():
            assert resolve_account_code_on_connection(conn, 1, GL_CONCEPT_CASH, branch_id=7) == "CUSTOM-CASH"

    def test_bank_root(self, app, mocker):
        mocker.patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True)
        conn = _FakeConnection(root_code="BANK-ROOT")
        with app.app_context():
            assert resolve_account_code_on_connection(conn, 1, GL_CONCEPT_BANK) == "BANK-ROOT"

    def test_no_orm_query_touches_session(self, app, mocker):
        from models.gl import GLAccountMapping

        mocker.patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True)
        query = mocker.patch.object(
            GLAccountMapping,
            "query",
            new_callable=mocker.PropertyMock,
            side_effect=AssertionError("ORM query used in connection resolver"),
        )
        conn = _FakeConnection(root_code="CASH-ROOT")
        with app.app_context():
            assert resolve_account_code_on_connection(conn, 1, GL_CONCEPT_CASH) == "CASH-ROOT"
        query.assert_not_called()

    def test_missing_configuration_fails_loudly(self, app, mocker):
        mocker.patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True)
        conn = _FakeConnection()
        with app.app_context(), pytest.raises(GLMappingError, match="No configured cash liquidity"):
            resolve_account_code_on_connection(conn, 1, GL_CONCEPT_CASH, branch_id=7)

    def test_non_liquidity_concept_fails_loudly(self, app, mocker):
        mocker.patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True)
        conn = _FakeConnection(root_code="1110")
        with app.app_context(), pytest.raises(GLMappingError, match="not liquidity-owned"):
            resolve_account_code_on_connection(conn, 1, "AR", branch_id=7)

    def test_disabled_flag_never_falls_back(self, app, mocker):
        mocker.patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=False)
        conn = _FakeConnection()
        with app.app_context(), pytest.raises(GLMappingError, match="refusing to guess"):
            resolve_account_code_on_connection(conn, 1, GL_CONCEPT_CASH)

    def test_pending_chart_row_in_transaction_is_visible(self, app, mocker):
        # The point of the raw-SQL path: a chart row written earlier in the
        # transaction (modelled here as already on the connection) is resolved
        # even though the ORM session has not flushed it.
        mocker.patch("services.gl_account_resolver.is_dynamic_gl_mapping_enabled", return_value=True)
        conn = _FakeConnection(parent_codes=["PENDING-ROOT"])
        with app.app_context():
            assert resolve_account_code_on_connection(conn, 1, GL_CONCEPT_CASH) == "PENDING-ROOT"
        assert any("JOIN gl_accounts p" in sql for sql, _ in conn.executed)


class TestResolveDynamic:
    def test_resolve_success(self, app, mocker):
        account = SimpleNamespace(tenant_id=1, is_active=True, is_header=False)
        mapping = SimpleNamespace(branch_id=None, gl_account_id=10)
        mocker.patch(
            "services.gl_account_resolver.is_dynamic_gl_mapping_enabled",
            return_value=True,
        )
        mocker.patch(
            "services.gl_account_resolver._find_active_mapping",
            return_value=mapping,
        )
        mocker.patch("services.gl_account_resolver._get_related", side_effect=[account])
        with app.app_context():
            assert resolve_gl_account(1, GL_CONCEPT_CASH) is account

    def test_resolve_missing_mapping(self, app, mocker):
        mocker.patch(
            "services.gl_account_resolver.is_dynamic_gl_mapping_enabled",
            return_value=True,
        )
        mocker.patch(
            "services.gl_account_resolver._find_active_mapping",
            return_value=None,
        )
        mocker.patch(
            "services.gl_account_resolver._raise_missing_or_inactive_mapping",
            side_effect=GLMappingError(1, "CASH", None, "missing"),
        )
        with app.app_context(), pytest.raises(GLMappingError):
            resolve_gl_account(1, GL_CONCEPT_CASH)
