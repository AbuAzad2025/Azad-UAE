"""Focused coverage tests for routes/owner/backups.py.

Exercises every route branch (scope authorization, typed confirmations,
one-shot restore previews, defensive filename/JSON handling, checksum and
audit writes, scheduled settings) through the real Flask test client with
owner permissions. BackupService and filesystem are mocked at the boundary.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

import pytest

from routes.owner import owner_bp

_SVC_METHODS = (
    "create_backup",
    "get_list_backups_context",
    "sanitize_filename",
    "user_may_access_backup",
    "get_backup_info",
    "verify_backup",
    "prepare_restore",
    "restore_backup_to_target_db",
    "restore_scoped_backup_to_target_db",
    "list_backups_for_user",
    "delete_backup",
    "backup_is_protected",
    "list_backups",
    "get_backup_stats",
    "get_schedule_settings",
    "get_schedule_state",
    "save_schedule_settings",
    "_sha256_file",
)


@contextmanager
def _ctx(tmp_path=None, *, global_owner=True):
    """Patch rendering, audit and the whole BackupService boundary."""
    svc = MagicMock()
    for name in _SVC_METHODS:
        setattr(svc, name, MagicMock(name=name))
    svc.sanitize_filename.side_effect = lambda name: name
    svc.user_may_access_backup.return_value = True

    audit = MagicMock()
    specs = [
        patch("routes.owner.backups.render_template", return_value="ok"),
        patch("routes.owner.backups.url_for", return_value="/owner/backups/list"),
        patch("routes.owner.backups._audit_owner_db_action", audit),
        patch("utils.auth_helpers.is_global_owner_user", return_value=global_owner),
        patch("services.backup_service.BackupService.BACKUP_DIR", str(tmp_path or ".")),
    ]
    for name in _SVC_METHODS:
        specs.append(patch(f"services.backup_service.BackupService.{name}", getattr(svc, name)))
    with ExitStack() as stack:
        for spec in specs:
            stack.enter_context(spec)
        yield svc, audit


@pytest.fixture
def client_owner(app_factory, bypass_owner_auth):
    return app_factory(owner_bp).test_client()


class TestPreviewHelpers:
    def test_consume_expired_preview(self):
        from routes.owner.backups import _RESTORE_PREVIEWS, _consume_preview

        _RESTORE_PREVIEWS["expired-sig"] = {"token": "t", "expires": 0}
        assert _consume_preview("expired-sig", "t") is False
        assert "expired-sig" not in _RESTORE_PREVIEWS

    def test_consume_missing_preview(self):
        from routes.owner.backups import _consume_preview

        assert _consume_preview("missing-sig", "t") is False


class TestBackupNow:
    def test_json_success_with_payload_description(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.create_backup.return_value = {"filename": "b.sql.gz", "size_mb": 2}
            resp = client_owner.post("/owner/backup-now", json={"description": "nightly"})
        assert resp.status_code == 200
        assert resp.get_json()["data"]["filename"] == "b.sql.gz"
        assert svc.create_backup.call_args.kwargs["description"] == "nightly"
        audit.assert_called_once()

    def test_json_success_form_description(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.create_backup.return_value = {"filename": "b.sql.gz", "size_mb": 1}
            resp = client_owner.post("/owner/backup-now?description=from_query", json={})
        assert resp.status_code == 200

    def test_json_success_default_description(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.create_backup.return_value = {"filename": "b.sql.gz", "size_mb": 1}
            resp = client_owner.post("/owner/backup-now", json={})
        assert resp.status_code == 200
        assert "System backup" in svc.create_backup.call_args.kwargs["description"]

    def test_json_failure(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.create_backup.return_value = None
            resp = client_owner.post("/owner/backup-now", json={})
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False
        audit.assert_not_called()

    def test_form_success(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.create_backup.return_value = {"filename": "b.sql.gz", "size_mb": 1}
            resp = client_owner.post("/owner/backup-now", data={"description": "d"})
        assert resp.status_code == 302

    def test_form_failure(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.create_backup.return_value = None
            resp = client_owner.post("/owner/backup-now", data={})
        assert resp.status_code == 302


class TestCreateScopedBackup:
    def test_system_scope_global(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.create_backup.return_value = {"filename": "sys.sql.gz"}
            resp = client_owner.post("/owner/backups/create", data={"scope": "system"})
        assert resp.status_code == 302
        assert svc.create_backup.call_args.kwargs["scope"] == "system"
        audit.assert_called_once()

    def test_system_scope_non_global_denied(self, client_owner, tmp_path):
        with _ctx(tmp_path, global_owner=False) as (svc, audit):
            resp = client_owner.post("/owner/backups/create", data={"scope": "system"})
        assert resp.status_code == 403
        audit.assert_called_once()
        svc.create_backup.assert_not_called()

    def test_tenant_scope_global_missing_tenant(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            resp = client_owner.post("/owner/backups/create", data={"scope": "tenant"})
        assert resp.status_code == 302
        svc.create_backup.assert_not_called()

    def test_tenant_scope_global_with_tenant(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.create_backup.return_value = {"filename": "t.sql.gz"}
            resp = client_owner.post("/owner/backups/create", data={"scope": "tenant", "tenant_id": "7"})
        assert resp.status_code == 302
        assert svc.create_backup.call_args.kwargs["tenant_id"] == 7

    def test_tenant_scope_non_global_no_active_tenant(self, client_owner, tmp_path):
        with (
            _ctx(tmp_path, global_owner=False) as (svc, _),
            patch("utils.tenanting.get_active_tenant_id", return_value=None),
        ):
            resp = client_owner.post("/owner/backups/create", data={"scope": "tenant"})
        assert resp.status_code == 403
        svc.create_backup.assert_not_called()

    def test_tenant_scope_non_global_mismatch(self, client_owner, tmp_path):
        with _ctx(tmp_path, global_owner=False) as (svc, audit):
            resp = client_owner.post("/owner/backups/create", data={"scope": "tenant", "tenant_id": "99"})
        assert resp.status_code == 403
        audit.assert_called_once()
        svc.create_backup.assert_not_called()

    def test_tenant_scope_non_global_uses_active(self, client_owner, tmp_path):
        with _ctx(tmp_path, global_owner=False) as (svc, _):
            svc.create_backup.return_value = {"filename": "t.sql.gz"}
            resp = client_owner.post("/owner/backups/create", data={"scope": "tenant", "tenant_id": "1"})
        assert resp.status_code == 302
        assert svc.create_backup.call_args.kwargs["tenant_id"] == 1

    def test_branch_scope_missing_branch(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            resp = client_owner.post("/owner/backups/create", data={"scope": "branch", "tenant_id": "1"})
        assert resp.status_code == 302
        svc.create_backup.assert_not_called()

    def test_branch_scope_non_global_mismatch(self, client_owner, tmp_path, bypass_owner_auth):
        with _ctx(tmp_path, global_owner=False) as (svc, audit):
            resp = client_owner.post(
                "/owner/backups/create",
                data={"scope": "branch", "tenant_id": "1", "branch_id": "999"},
            )
        assert resp.status_code == 403
        audit.assert_called_once()
        svc.create_backup.assert_not_called()

    def test_branch_scope_non_global_match(self, client_owner, tmp_path, bypass_owner_auth):
        bypass_owner_auth.branch_id = 55
        with _ctx(tmp_path, global_owner=False) as (svc, _):
            svc.create_backup.return_value = {"filename": "br.sql.gz"}
            resp = client_owner.post(
                "/owner/backups/create",
                data={"scope": "branch", "tenant_id": "1", "branch_id": "55"},
            )
        assert resp.status_code == 302
        svc.create_backup.assert_called_once()

    def test_branch_scope_global_with_branch(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.create_backup.return_value = {"filename": "br.sql.gz"}
            resp = client_owner.post(
                "/owner/backups/create",
                data={"scope": "branch", "tenant_id": "1", "branch_id": "5"},
            )
        assert resp.status_code == 302
        svc.create_backup.assert_called_once()

    def test_store_scope_missing_store(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            resp = client_owner.post("/owner/backups/create", data={"scope": "store", "tenant_id": "1"})
        assert resp.status_code == 302
        svc.create_backup.assert_not_called()

    def test_store_scope_with_store(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.create_backup.return_value = {"filename": "s.sql.gz"}
            resp = client_owner.post(
                "/owner/backups/create", data={"scope": "store", "tenant_id": "1", "store_id": "9"}
            )
        assert resp.status_code == 302
        assert svc.create_backup.call_args.kwargs["store_id"] == 9

    def test_unsupported_scope(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            resp = client_owner.post("/owner/backups/create", data={"scope": "galaxy"})
        assert resp.status_code == 302
        svc.create_backup.assert_not_called()

    def test_create_failure(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.create_backup.return_value = None
            resp = client_owner.post("/owner/backups/create", data={"scope": "system"})
        assert resp.status_code == 302


class TestListInfoVerify:
    def test_list(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.get_list_backups_context.return_value = {
                "backups": [],
                "stats": {},
                "schedule_settings": {},
                "schedule_state": {},
                "backup_dir": ".",
                "pg_tools": {},
                "tenants": [],
                "branches": [],
                "stores": [],
                "is_platform_owner": True,
                "now": None,
            }
            assert client_owner.get("/owner/backups/list").status_code == 200

    def test_info_invalid_filename(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.sanitize_filename.side_effect = None
            svc.sanitize_filename.return_value = None
            assert client_owner.get("/owner/backups/info/..evil").status_code == 400

    def test_info_not_found(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.get_backup_info.return_value = None
            assert client_owner.get("/owner/backups/info/b.sql.gz").status_code == 404

    def test_info_success(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.get_backup_info.return_value = {"size_mb": 1}
            resp = client_owner.get("/owner/backups/info/b.sql.gz")
        assert resp.status_code == 200
        assert resp.get_json()["data"]["info"] == {"size_mb": 1}

    def test_verify_denied(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.user_may_access_backup.return_value = False
            assert client_owner.post("/owner/backups/verify/b.sql.gz").status_code == 403

    def test_verify_valid(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.verify_backup.return_value = {"valid": True, "format": "pg"}
            resp = client_owner.post("/owner/backups/verify/b.sql.gz")
        assert resp.get_json()["data"]["verified"] is True
        audit.assert_called_once()

    def test_verify_invalid(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.verify_backup.return_value = {"valid": False}
            resp = client_owner.post("/owner/backups/verify/b.sql.gz")
        assert resp.get_json()["data"]["verified"] is False


class TestPrepareRestore:
    def test_denied(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.user_may_access_backup.return_value = False
            assert client_owner.get("/owner/backups/prepare-restore/b.sql.gz").status_code == 302
            svc.prepare_restore.assert_not_called()

    def test_post_returns_json(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.prepare_restore.return_value = {"ok": True, "commands": ["psql"]}
            resp = client_owner.post("/owner/backups/prepare-restore/b.sql.gz", data={"remap": "1"})
        assert resp.status_code == 200
        assert resp.get_json()["data"]["ok"] is True

    def test_get_failure_flashes(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.prepare_restore.return_value = {"ok": False, "error": "boom"}
            resp = client_owner.get("/owner/backups/prepare-restore/b.sql.gz")
        assert resp.status_code == 302

    def test_get_success_renders(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.prepare_restore.return_value = {
                "ok": True,
                "commands": ["psql"],
                "mode": "tenant_restore_to_new_db",
                "remap": True,
            }
            svc.get_backup_info.return_value = {"size_mb": 1}
            assert client_owner.get("/owner/backups/prepare-restore/b.sql.gz").status_code == 200

    def test_get_json_format(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.prepare_restore.return_value = {"ok": True}
            resp = client_owner.get("/owner/backups/prepare-restore/b.sql.gz?format=json")
        assert resp.status_code == 200


class TestRestoreTarget:
    _FORM = {
        "target_database_url": "postgresql://u:p@localhost/copy_db",
        "restore_confirm": "RESTORE CONFIRM",
    }

    def test_denied_filename(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.sanitize_filename.side_effect = None
            svc.sanitize_filename.return_value = None
            assert client_owner.post("/owner/backups/restore-target/x", data=self._FORM).status_code == 302

    def test_denied_non_global(self, client_owner, tmp_path):
        with _ctx(tmp_path, global_owner=False) as (svc, _):
            assert client_owner.post("/owner/backups/restore-target/b.sql.gz", data=self._FORM).status_code == 302

    def test_no_target_url(self, client_owner, tmp_path, monkeypatch):
        monkeypatch.delenv("TARGET_TEST_DATABASE_URL", raising=False)
        with _ctx(tmp_path) as (svc, _):
            resp = client_owner.post("/owner/backups/restore-target/b.sql.gz", data={})
        assert resp.status_code == 302
        svc.restore_backup_to_target_db.assert_not_called()

    def test_target_url_from_env(self, client_owner, tmp_path, monkeypatch):
        monkeypatch.setenv("TARGET_TEST_DATABASE_URL", "postgresql://u:p@localhost/copy_db")
        with _ctx(tmp_path) as (svc, _):
            svc.restore_backup_to_target_db.return_value = {"ok": False, "errors": ["nope"]}
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={"restore_confirm": "RESTORE CONFIRM", "dry_run": "1"},
            )
        assert resp.status_code == 302
        assert svc.restore_backup_to_target_db.called

    def test_unsafe_uploads_path_denied(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "restore_uploads": "1", "uploads_destination": "C:\\Windows\\Temp"},
            )
        assert resp.status_code == 302
        audit.assert_called_once()
        svc.restore_backup_to_target_db.assert_not_called()

    def test_wrong_confirmation(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "restore_confirm": "wrong"},
            )
        assert resp.status_code == 302
        audit.assert_called_once()
        svc.restore_backup_to_target_db.assert_not_called()

    def test_scoped_remap_confirmation(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.get_backup_info.return_value = {"manifest": {"backup_scope": "tenant"}}
            svc.restore_scoped_backup_to_target_db.return_value = {"ok": False, "errors": ["bad"]}
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "restore_confirm": "REMAP CONFIRM", "remap": "1", "dry_run": "1"},
            )
        assert resp.status_code == 302
        svc.restore_scoped_backup_to_target_db.assert_called_once()

    def test_blank_uploads_destination(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.restore_backup_to_target_db.return_value = {"ok": False, "errors": ["bad"]}
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "dry_run": "1", "restore_uploads": "1", "uploads_destination": ""},
            )
        assert resp.status_code == 302
        svc.restore_backup_to_target_db.assert_called_once()

    def test_safe_uploads_destination(self, client_owner, tmp_path):
        with (
            _ctx(tmp_path) as (svc, _),
            patch("services.backup_service.BackupService._BASEDIR", str(tmp_path)),
        ):
            svc.get_backup_info.return_value = {"manifest": {"backup_scope": "tenant"}}
            svc.restore_scoped_backup_to_target_db.return_value = {"ok": False, "errors": ["bad"]}
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={
                    **self._FORM,
                    "dry_run": "1",
                    "restore_uploads": "1",
                    "uploads_destination": str(tmp_path / "uploads"),
                },
            )
        assert resp.status_code == 302
        kwargs = svc.restore_scoped_backup_to_target_db.call_args.kwargs
        assert kwargs["uploads_dest_root"] == str(tmp_path / "uploads")

    def test_preview_token_mismatch(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.restore_backup_to_target_db.return_value = {"ok": True, "target_db": "copy_db"}
            preview = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "dry_run": "1"},
                headers={"Accept": "application/json"},
            )
            token = preview.get_json()["data"]["preview_token"]
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "preview_token": token + "_bad"},
            )
        assert resp.status_code == 302
        assert svc.restore_backup_to_target_db.call_count == 1
        assert audit.call_args[0][0] == "restore_preview_required"

    def test_expired_preview_cleanup(self, client_owner, tmp_path):
        from routes.owner.backups import _RESTORE_PREVIEWS

        _RESTORE_PREVIEWS["expired-signature"] = {"token": "x", "expires": 0}
        with _ctx(tmp_path) as (svc, _):
            svc.restore_backup_to_target_db.return_value = {"ok": True, "target_db": "copy_db"}
            client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "dry_run": "1"},
                headers={"Accept": "application/json"},
            )
        assert "expired-signature" not in _RESTORE_PREVIEWS

    def test_preview_required(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            resp = client_owner.post("/owner/backups/restore-target/b.sql.gz", data=self._FORM)
        assert resp.status_code == 302
        audit.assert_called_once()
        svc.restore_backup_to_target_db.assert_not_called()

    def test_dry_run_json_with_token(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.restore_backup_to_target_db.return_value = {"ok": True, "target_db": "copy_db"}
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "dry_run": "1"},
                headers={"Accept": "application/json"},
            )
        assert resp.status_code == 200
        token = resp.get_json()["data"]["preview_token"]
        assert token
        assert audit.call_args[0][0] == "restore_backup_dry_run"

    def test_dry_run_flash_then_live(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.restore_backup_to_target_db.return_value = {"ok": True, "target_db": "copy_db"}
            preview = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "dry_run": "1"},
            )
            assert preview.status_code == 302
            # Recover the token from the last audit payload flashed on the redirect.
            token = audit.call_args[0][1]["preview_token"]
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "preview_token": token},
            )
        assert resp.status_code == 302
        assert svc.restore_backup_to_target_db.call_count == 2
        assert audit.call_args[0][0] == "restore_backup_target"

    def test_checksum_success_and_exception(self, client_owner, tmp_path):
        (tmp_path / "b.sql.gz").write_bytes(b"data")
        with _ctx(tmp_path) as (svc, _):
            svc.restore_backup_to_target_db.return_value = {"ok": False, "errors": ["bad"]}
            svc._sha256_file.return_value = "abc"
            client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "dry_run": "1"},
            )
            svc._sha256_file.side_effect = RuntimeError("io")
            client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "dry_run": "1"},
            )

    def test_restore_failure_audited(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.restore_backup_to_target_db.return_value = {"ok": False, "errors": ["bad"]}
            resp = client_owner.post(
                "/owner/backups/restore-target/b.sql.gz",
                data={**self._FORM, "dry_run": "1"},
            )
        assert resp.status_code == 302
        assert audit.call_args[0][0] == "restore_backup_failed"


class TestDeleteBackup:
    def test_invalid_filename(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.sanitize_filename.return_value = None
            resp = client_owner.post("/owner/backups/delete", data={"filename": "..evil"})
        assert resp.status_code == 302
        svc.delete_backup.assert_not_called()

    def test_access_denied(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.user_may_access_backup.return_value = False
            resp = client_owner.post("/owner/backups/delete", data={"filename": "b.sql.gz"})
        assert resp.status_code == 302
        svc.delete_backup.assert_not_called()

    def test_not_listed(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.list_backups_for_user.return_value = []
            resp = client_owner.post("/owner/backups/delete", data={"filename": "b.sql.gz"})
        assert resp.status_code == 302
        svc.delete_backup.assert_not_called()

    def test_wrong_confirmation(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.list_backups_for_user.return_value = [{"filename": "b.sql.gz", "manual": True}]
            resp = client_owner.post("/owner/backups/delete", data={"filename": "b.sql.gz"})
        assert resp.status_code == 302
        audit.assert_called_once()
        svc.delete_backup.assert_not_called()

    def test_auto_backup_denied(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.list_backups_for_user.return_value = [{"filename": "b.sql.gz", "manual": False}]
            resp = client_owner.post(
                "/owner/backups/delete",
                data={"filename": "b.sql.gz", "confirm_delete": "DELETE BACKUP"},
            )
        assert resp.status_code == 302
        audit.assert_called_once()
        svc.delete_backup.assert_not_called()

    def test_protected_denied(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.list_backups_for_user.return_value = [{"filename": "b.sql.gz", "manual": True}]
            svc.backup_is_protected.return_value = True
            resp = client_owner.post(
                "/owner/backups/delete",
                data={"filename": "b.sql.gz", "confirm_delete": "DELETE BACKUP"},
            )
        assert resp.status_code == 302
        audit.assert_called_once()
        svc.delete_backup.assert_not_called()

    def test_checksum_branches_and_success(self, client_owner, tmp_path):
        (tmp_path / "b.sql.gz").write_bytes(b"data")
        with _ctx(tmp_path) as (svc, audit):
            svc.list_backups_for_user.return_value = [{"filename": "b.sql.gz", "manual": True}]
            svc.backup_is_protected.return_value = False
            svc._sha256_file.return_value = "hash"
            svc.delete_backup.return_value = True
            resp = client_owner.post(
                "/owner/backups/delete",
                data={"filename": "b.sql.gz", "confirm_delete": "DELETE BACKUP"},
            )
        assert resp.status_code == 302
        svc.delete_backup.assert_called_once()
        assert audit.call_args[0][0] == "delete_backup"

    def test_delete_success_without_file(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.list_backups_for_user.return_value = [{"filename": "b.sql.gz", "manual": True}]
            svc.backup_is_protected.return_value = False
            svc.delete_backup.return_value = True
            resp = client_owner.post(
                "/owner/backups/delete",
                data={"filename": "b.sql.gz", "confirm_delete": "DELETE BACKUP"},
            )
        assert resp.status_code == 302
        svc.delete_backup.assert_called_once()

    def test_checksum_exception_and_failure(self, client_owner, tmp_path):
        (tmp_path / "b.sql.gz").write_bytes(b"data")
        with _ctx(tmp_path) as (svc, audit):
            svc.list_backups_for_user.return_value = [{"filename": "b.sql.gz", "manual": True}]
            svc.backup_is_protected.return_value = False
            svc._sha256_file.side_effect = RuntimeError("io")
            svc.delete_backup.return_value = False
            resp = client_owner.post(
                "/owner/backups/delete",
                data={"filename": "b.sql.gz", "confirm_delete": "DELETE BACKUP"},
            )
        assert resp.status_code == 302
        assert audit.call_args[0][0] == "delete_backup_failed"


class TestDownloadBackup:
    def test_denied(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, audit):
            svc.user_may_access_backup.return_value = False
            resp = client_owner.get("/owner/backups/download/b.sql.gz")
        assert resp.status_code == 302
        audit.assert_called_once()

    def test_missing_file(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            resp = client_owner.get("/owner/backups/download/gone.sql.gz")
        assert resp.status_code == 302
        svc.user_may_access_backup.assert_called_once()

    def test_success_gzip(self, client_owner, tmp_path):
        (tmp_path / "b.sql.gz").write_bytes(b"gz-data")
        with _ctx(tmp_path) as (svc, audit):
            resp = client_owner.get("/owner/backups/download/b.sql.gz")
        assert resp.status_code == 200
        assert resp.data == b"gz-data"
        assert audit.call_args[0][0] == "download_backup"

    def test_success_octet_stream(self, client_owner, tmp_path):
        (tmp_path / "b.bak").write_bytes(b"raw")
        with _ctx(tmp_path) as (svc, _):
            resp = client_owner.get("/owner/backups/download/b.bak")
        assert resp.status_code == 200

    def test_send_file_exception(self, client_owner, tmp_path):
        (tmp_path / "b.sql.gz").write_bytes(b"data")
        with _ctx(tmp_path), patch("flask.send_file", side_effect=RuntimeError("io")):
            resp = client_owner.get("/owner/backups/download/b.sql.gz")
        assert resp.status_code == 302


class TestScheduledBackups:
    def test_get(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            svc.get_schedule_settings.return_value = {"enabled": True}
            svc.get_schedule_state.return_value = {}
            svc.list_backups.return_value = []
            svc.get_backup_stats.return_value = {}
            assert client_owner.get("/owner/scheduled-backups").status_code == 200

    def test_post(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            resp = client_owner.post(
                "/owner/scheduled-backups",
                data={"enabled": "on", "frequency": "weekly", "backup_time": "04:00", "keep_count": "9"},
            )
        assert resp.status_code == 302
        svc.save_schedule_settings.assert_called_once_with(
            {
                "enabled": True,
                "frequency": "weekly",
                "backup_time": "04:00",
                "keep_count": 9,
            }
        )

    def test_post_keep_count_default(self, client_owner, tmp_path):
        with _ctx(tmp_path) as (svc, _):
            resp = client_owner.post("/owner/scheduled-backups", data={"enabled": "off", "keep_count": "0"})
        assert resp.status_code == 302
        assert svc.save_schedule_settings.call_args[0][0]["keep_count"] == 5
