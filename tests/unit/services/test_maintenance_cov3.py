"""Coverage boost for services/maintenance_service.py.

Targets: fix_cost_centers_index error path, rebuild_gl_tree cleanup_extra /
errors / invalid-tree / no-change paths, _default_for_type decimal+float,
fix_default_tenant_metadata skip-default + now() write, regenerate backup
manifest + str fallbacks, run_default_tenant_maintenance non-dry-run with
conflicts, cleanup failure path. Real calls; engine mocked only at boundary.
"""

from __future__ import annotations

from unittest.mock import MagicMock


class TestFixCostCentersIndexError:
    def test_drop_failure_still_deletes(self, mocker):
        from services import maintenance_service as ms
        from services.maintenance_service import MaintenanceService

        conn = MagicMock(name="conn")
        delete_result = MagicMock(rowcount=3)
        conn.execute.side_effect = [RuntimeError("no idx"), delete_result]
        engine = MagicMock(name="engine")
        engine.begin.return_value.__enter__.return_value = conn
        engine.begin.return_value.__exit__.return_value = False
        mocker.patch.object(ms, "create_engine", return_value=engine)
        result = MaintenanceService.fix_cost_centers_index()
        assert result["dropped_index"] is False
        assert result["deleted_rows"] == 3


class TestRebuildGlTreeBranches:
    def _mocks(self, mocker, app, build_return, valid=True, extra=None, missing=None):
        mocker.patch("app.create_app", return_value=app)
        build = mocker.patch("services.gl_tree_builder.GLTreeBuilder.build", return_value=build_return)
        validate = mocker.patch(
            "services.gl_tree_builder.GLTreeBuilder.validate_tree",
            return_value={
                "valid": valid,
                "total_accounts": 5,
                "core_accounts_found": 5,
                "extra_accounts": extra or [],
                "issues": [] if valid else [{"code": "X", "issue": "bad"}],
                "missing_core_accounts": missing or [],
            },
        )
        return build, validate

    def test_cleanup_extra_errors_and_invalid_tree(self, mocker, app, sample_tenant, capsys):
        from services.maintenance_service import MaintenanceService

        audit = {
            "created": [],
            "updated": [],
            "converted": [],
            "deactivated": [{"code": "9999"}],
            "errors": [{"code": "E1", "error": "boom"}],
        }
        self._mocks(mocker, app, audit, valid=False, extra=["9999"], missing=["1000"])
        result = MaintenanceService.rebuild_gl_tree(cleanup_extra=True)
        assert result["total_deactivated"] >= 1
        out = capsys.readouterr().out
        assert "Deactivated" in out
        assert "WARNING" in out

    def test_no_change_tenant_not_counted(self, mocker, app, sample_tenant):
        from services.maintenance_service import MaintenanceService

        audit = {"created": [], "updated": [], "converted": [], "deactivated": [], "errors": []}
        self._mocks(mocker, app, audit, valid=True)
        result = MaintenanceService.rebuild_gl_tree(cleanup_extra=False)
        assert result["tenants_updated"] == 0
        assert result["total_created"] == 0

    def test_valid_tree_with_extra_accounts_prints(self, mocker, app, sample_tenant, capsys):
        from services.maintenance_service import MaintenanceService

        audit = {"created": [{"code": "1"}], "updated": [], "converted": [], "deactivated": [], "errors": []}
        self._mocks(mocker, app, audit, valid=True, extra=["9999"])
        MaintenanceService.rebuild_gl_tree(cleanup_extra=True)
        out = capsys.readouterr().out
        assert "Extra accounts found: 1" in out
        assert "Validation: ✅" in out

    def test_invalid_tree_without_missing_cores(self, mocker, app, sample_tenant, capsys):
        from services.maintenance_service import MaintenanceService

        audit = {"created": [], "updated": [], "converted": [], "deactivated": [], "errors": []}
        self._mocks(mocker, app, audit, valid=False, extra=[], missing=[])
        MaintenanceService.rebuild_gl_tree(cleanup_extra=False)
        out = capsys.readouterr().out
        assert "Validation: ❌" in out


class TestDefaultForTypeExtra:
    def test_decimal_and_float(self):
        from services.maintenance_service import MaintenanceService

        assert MaintenanceService._default_for_type("decimal") == 0
        assert MaintenanceService._default_for_type("float") == 0
        assert MaintenanceService._default_for_type("character varying(50)") == ""


class TestFixDefaultTenantMetadataBranches:
class TestCleanupFailure:
