"""Focused coverage tests for routes/owner/monitoring.py.

Exercises every route branch (success and failure paths, validation errors,
typed confirmations, defensive JSON parsing and audit writes) through the real
Flask test client with owner permissions. Only service/DB boundaries are
mocked.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from routes.owner import owner_bp


@contextmanager
def _ctx(**over):
    """Patch boundary services and rendering for routes.owner.monitoring."""
    atomic = MagicMock()
    atomic.return_value.__enter__ = MagicMock(return_value=None)
    atomic.return_value.__exit__ = MagicMock(return_value=False)
    if over.get("atomic_exc"):
        atomic.return_value.__enter__.side_effect = RuntimeError("atomic boom")

    specs = [
        patch("routes.owner.monitoring.render_template", return_value="ok"),
        patch("routes.owner.monitoring.url_for", return_value="/owner/dashboard"),
        patch("routes.owner.monitoring.atomic_transaction", atomic),
        patch("routes.owner.monitoring._invalidate_owner_changes"),
        patch("routes.owner.monitoring.db.session"),
        patch("services.logging_core.LoggingCore.log_audit"),
    ]
    with ExitStack() as stack:
        for spec in specs:
            stack.enter_context(spec)
        yield {"atomic": atomic}


@pytest.fixture
def client_owner(app_factory, bypass_owner_auth):
    return app_factory(owner_bp).test_client()


def _pagination(items=None):
    p = MagicMock()
    p.items = items if items is not None else []
    return p


def _error_log(**kw):
    log = MagicMock()
    log.id = kw.get("id", 1)
    log.user_id = kw.get("user_id", 7)
    log.category = kw.get("category", "c")
    log.level = kw.get("level", "error")
    log.source = kw.get("source", "s")
    log.fingerprint = kw.get("fingerprint")
    log.occurrence_count = kw.get("occurrence_count")
    log.first_seen_at = kw.get("first_seen_at", datetime(2024, 1, 1))
    log.last_seen_at = kw.get("last_seen_at")
    log.request_id = kw.get("request_id")
    log.environment = kw.get("environment")
    log.app_version = kw.get("app_version")
    log.url = kw.get("url")
    log.method = kw.get("method")
    log.ip_address = kw.get("ip_address")
    log.tenant_id = kw.get("tenant_id", 1)
    log.message = kw.get("message", "m")
    log.exception_type = kw.get("exception_type")
    log.stack_trace = kw.get("stack_trace")
    log.request_data = kw.get("request_data", {"a": 1})
    return log


class TestSystemHealth:
    def test_success(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.health_service.HealthCheckService.get_health_data",
                return_value={"ok": True},
            ),
            patch(
                "services.health_service.HealthCheckService.run_full_health_check",
                return_value={"overall_status": "healthy"},
            ),
        ):
            assert client_owner.get("/owner/system-health").status_code == 200

    def test_error(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.health_service.HealthCheckService.get_health_data",
                side_effect=RuntimeError("down"),
            ),
        ):
            assert client_owner.get("/owner/system-health").status_code == 302


class TestActivityAndMetrics:
    def test_activity_monitor(self, client_owner):
        ctx = {"recent_audits": [], "active_users": [], "recent_sales": [], "stats": {}}
        with _ctx(), patch("services.logging_core.LoggingCore.get_activity_context", return_value=ctx):
            assert client_owner.get("/owner/activity-monitor").status_code == 200

    def test_performance_metrics(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.logging_core.LoggingCore.get_performance_metrics_data",
                return_value={},
            ),
        ):
            assert client_owner.get("/owner/performance-metrics").status_code == 200

    def test_login_history(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.owner_ops_service.OwnerOpsService.login_history_pagination",
                return_value=_pagination(),
            ),
            patch("services.owner_ops_service.OwnerOpsService.login_history_users", return_value=[]),
            patch("services.owner_ops_service.OwnerOpsService.login_history_stats", return_value={}),
        ):
            resp = client_owner.get("/owner/login-history?page=2&user_id=1&success=true")
        assert resp.status_code == 200

    def test_login_history_defaults(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.owner_ops_service.OwnerOpsService.login_history_pagination",
                return_value=_pagination(),
            ),
            patch("services.owner_ops_service.OwnerOpsService.login_history_users", return_value=[]),
            patch("services.owner_ops_service.OwnerOpsService.login_history_stats", return_value={}),
        ):
            assert client_owner.get("/owner/login-history").status_code == 200


class TestNotifications:
    def test_list(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.notification_service.NotificationService.get_recent_notifications",
                return_value=[],
            ),
        ):
            assert client_owner.get("/owner/notifications").status_code == 200

    def test_mark_read(self, client_owner):
        with _ctx(), patch("services.notification_service.NotificationService.mark_as_read") as mark:
            assert client_owner.post("/owner/notifications/3/read").status_code == 302
        assert mark.call_args[0][0] == 3

    def test_purge_wrong_confirmation(self, client_owner):
        with _ctx(), patch("services.notification_service.NotificationService.purge") as purge:
            resp = client_owner.post("/owner/notifications/purge", data={"confirm_purge": "no"})
        assert resp.status_code == 302
        purge.assert_not_called()

    def test_purge_success(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.notification_service.NotificationService.purge",
                return_value=4,
            ) as purge,
        ):
            resp = client_owner.post("/owner/notifications/purge", data={"confirm_purge": "PURGE NOTIFICATIONS"})
        assert resp.status_code == 302
        purge.assert_called_once()


class TestSecurityAlerts:
    def test_list_with_filters(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.owner_ops_service.OwnerOpsService.security_alerts_pagination",
                return_value=_pagination(),
            ),
            patch("services.owner_ops_service.OwnerOpsService.security_alert_stats", return_value={}),
        ):
            assert client_owner.get("/owner/security-alerts?severity=high&page=3").status_code == 200

    def test_list_no_filters(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.owner_ops_service.OwnerOpsService.security_alerts_pagination",
                return_value=_pagination(),
            ),
            patch("services.owner_ops_service.OwnerOpsService.security_alert_stats", return_value={}),
        ):
            assert client_owner.get("/owner/security-alerts").status_code == 200

    def test_resolve_success(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.owner_ops_service.OwnerOpsService.get_security_alert_or_404",
                return_value=MagicMock(),
            ),
        ):
            assert client_owner.post("/owner/security-alerts/1/resolve").status_code == 302

    def test_resolve_exception(self, client_owner):
        with (
            _ctx(atomic_exc=True),
            patch(
                "services.owner_ops_service.OwnerOpsService.get_security_alert_or_404",
                return_value=MagicMock(),
            ),
        ):
            assert client_owner.post("/owner/security-alerts/1/resolve").status_code == 302


class TestIpWhitelist:
    def test_get_list_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=[{"ip": "1.1.1.1"}])
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.get("/owner/ip-whitelist").status_code == 200

    def test_get_json_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips='[{"ip": "2.2.2.2"}]')
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.get("/owner/ip-whitelist").status_code == 200

    def test_get_invalid_json_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips="not json")
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.get("/owner/ip-whitelist").status_code == 200

    def test_get_non_list_json_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips='{"ip": "2.2.2.2"}')
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.get("/owner/ip-whitelist").status_code == 200

    def test_get_empty_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=None)
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.get("/owner/ip-whitelist").status_code == 200

    def test_post_blank_ip(self, client_owner):
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=MagicMock()):
            assert client_owner.post("/owner/ip-whitelist", data={"ip_address": "  "}).status_code == 302

    def test_post_invalid_ip(self, client_owner):
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=MagicMock()):
            assert client_owner.post("/owner/ip-whitelist", data={"ip_address": "999.1.1.1"}).status_code == 302

    def test_post_success_list_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=[{"ip": "1.1.1.1"}])
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            resp = client_owner.post(
                "/owner/ip-whitelist",
                data={"ip_address": "8.8.8.8", "description": "dns"},
            )
        assert resp.status_code == 302
        assert "8.8.8.8" in settings.owner_whitelist_ips

    def test_post_success_json_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips='[{"ip": "1.1.1.1"}]')
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.post("/owner/ip-whitelist", data={"ip_address": "8.8.4.4"}).status_code == 302

    def test_post_success_invalid_json_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips="garbage")
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.post("/owner/ip-whitelist", data={"ip_address": "8.8.4.5"}).status_code == 302

    def test_post_success_empty_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=None)
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.post("/owner/ip-whitelist", data={"ip_address": "1.0.0.1"}).status_code == 302

    def test_post_duplicate(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=[{"ip": "1.1.1.1"}])
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            resp = client_owner.post("/owner/ip-whitelist", data={"ip_address": "1.1.1.1"})
        assert resp.status_code == 302
        assert len(settings.owner_whitelist_ips) == 1

    def test_post_exception(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=[])
        with (
            _ctx(atomic_exc=True),
            patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings),
        ):
            assert client_owner.post("/owner/ip-whitelist", data={"ip_address": "4.4.4.4"}).status_code == 302

    def test_delete_valid_list_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=[{"ip": "1.1.1.1"}])
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            resp = client_owner.post("/owner/ip-whitelist/0/delete")
        assert resp.status_code == 302
        assert settings.owner_whitelist_ips == "[]"

    def test_delete_valid_json_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips='[{"ip": "1.1.1.1"}]')
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.post("/owner/ip-whitelist/0/delete").status_code == 302

    def test_delete_invalid_json_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips="garbage")
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.post("/owner/ip-whitelist/0/delete").status_code == 302

    def test_delete_empty_shape(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=None)
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.post("/owner/ip-whitelist/0/delete").status_code == 302

    def test_delete_out_of_range(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=[])
        with _ctx(), patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings):
            assert client_owner.post("/owner/ip-whitelist/9/delete").status_code == 302

    def test_delete_exception(self, client_owner):
        settings = MagicMock(owner_whitelist_ips=[{"ip": "1.1.1.1"}])
        with (
            _ctx(atomic_exc=True),
            patch("routes.owner.monitoring.SystemSettings.get_current", return_value=settings),
        ):
            assert client_owner.post("/owner/ip-whitelist/0/delete").status_code == 302


class TestApiKeys:
    def test_get(self, client_owner):
        with _ctx(), patch("services.owner_ops_service.OwnerOpsService.list_api_keys", return_value=[]):
            assert client_owner.get("/owner/api-keys").status_code == 200

    def test_blank_name(self, client_owner):
        with _ctx():
            assert client_owner.post("/owner/api-keys", data={"service": "s"}).status_code == 302

    def test_blank_service(self, client_owner):
        with _ctx():
            assert client_owner.post("/owner/api-keys", data={"name": "n"}).status_code == 302

    def test_invalid_scope(self, client_owner):
        with _ctx():
            assert (
                client_owner.post(
                    "/owner/api-keys",
                    data={"name": "n", "service": "s", "scope": "admin"},
                ).status_code
                == 302
            )

    def test_vault_key_without_tenant(self, client_owner):
        with _ctx(), patch("routes.owner.monitoring.get_active_tenant_id", return_value=None):
            assert (
                client_owner.post("/owner/api-keys", data={"name": "n", "service": "payment_vault"}).status_code == 302
            )

    def test_vault_key_with_form_tenant(self, client_owner):
        with _ctx():
            resp = client_owner.post(
                "/owner/api-keys",
                data={"name": "n", "service": "payment_vault", "tenant_id": "5"},
            )
        assert resp.status_code == 302

    def test_vault_key_uses_active_tenant(self, client_owner):
        with _ctx(), patch("routes.owner.monitoring.get_active_tenant_id", return_value=3):
            resp = client_owner.post("/owner/api-keys", data={"name": "n", "service": "payment_vault"})
        assert resp.status_code == 302

    def test_success_read_scope(self, client_owner):
        with _ctx(), patch("routes.owner.monitoring.APIKey") as key_cls:
            key_cls.generate_key.return_value = "k" * 16
            key_cls.return_value = MagicMock(key="k" * 16)
            resp = client_owner.post(
                "/owner/api-keys",
                data={"name": "n", "service": "s", "scope": "read", "tenant_id": "2"},
            )
        assert resp.status_code == 302

    def test_exception(self, client_owner):
        with _ctx(atomic_exc=True), patch("routes.owner.monitoring.APIKey") as key_cls:
            key_cls.generate_key.return_value = "k" * 16
            key_cls.return_value = MagicMock(key="k" * 16)
            assert client_owner.post("/owner/api-keys", data={"name": "n", "service": "s"}).status_code == 302

    def test_toggle_success(self, client_owner):
        key = MagicMock(is_active=False)
        with (
            _ctx(),
            patch(
                "services.owner_ops_service.OwnerOpsService.get_api_key_or_404",
                return_value=key,
            ),
        ):
            assert client_owner.post("/owner/api-keys/1/toggle").status_code == 302
        assert key.is_active is True

    def test_toggle_exception(self, client_owner):
        with (
            _ctx(atomic_exc=True),
            patch(
                "services.owner_ops_service.OwnerOpsService.get_api_key_or_404",
                return_value=MagicMock(is_active=True),
            ),
        ):
            assert client_owner.post("/owner/api-keys/1/toggle").status_code == 302


class TestErrorAuditLogs:
    def test_list_with_and_without_users(self, client_owner):
        user = MagicMock()
        user.id = 7
        user.get_display_name.return_value = None
        user.username = "u7"
        named = MagicMock()
        named.id = 8
        named.get_display_name.return_value = "Named User"
        named.username = "u8"
        logs = [_error_log(user_id=7), _error_log(id=2, user_id=8, fingerprint="fp"), _error_log(id=3, user_id=None)]
        with (
            _ctx(),
            patch(
                "services.logging_core.LoggingCore.get_error_logs",
                return_value=(logs, _pagination(), [], [], [], {}),
            ),
            patch(
                "services.owner_ops_service.OwnerOpsService.get_users_by_ids",
                return_value=[user, named],
            ),
        ):
            resp = client_owner.get(
                "/owner/error-audit-logs?category=c&level=error&resolved=1&source=s"
                "&from_date=2024-01-01&to_date=2024-02-01&search=m&page=2"
            )
        assert resp.status_code == 200

    def test_list_empty(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.logging_core.LoggingCore.get_error_logs",
                return_value=([], _pagination(), [], [], [], {}),
            ),
            patch("services.owner_ops_service.OwnerOpsService.get_users_by_ids", return_value=[]),
        ):
            assert client_owner.get("/owner/error-audit-logs").status_code == 200

    def test_resolve_ok(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.logging_core.LoggingCore.mark_error_resolved",
                return_value=True,
            ),
        ):
            assert client_owner.post("/owner/error-audit-logs/1/resolve", data={"note": "done"}).status_code == 302

    def test_resolve_fail(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.logging_core.LoggingCore.mark_error_resolved",
                return_value=False,
            ),
        ):
            assert client_owner.post("/owner/error-audit-logs/1/resolve").status_code == 302

    def test_export_success(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.logging_core.LoggingCore.export_error_logs",
                return_value=("{}", "application/json", "logs.json"),
            ),
            patch("services.logging_core.LoggingCore._last_export_count", 5),
            patch("services.logging_core.LoggingCore.log_audit") as audit,
        ):
            resp = client_owner.get("/owner/error-audit-logs/export?format=json&category=c")
        assert resp.status_code == 200
        assert resp.headers["Content-Type"].startswith("application/json")
        audit.assert_called_once()

    def test_export_exception(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.logging_core.LoggingCore.export_error_logs",
                side_effect=RuntimeError("bad format"),
            ),
        ):
            assert client_owner.get("/owner/error-audit-logs/export").status_code == 302

    def test_clear_wrong_confirmation(self, client_owner):
        with _ctx(), patch("services.logging_core.LoggingCore.clear_all_error_logs") as clear:
            resp = client_owner.post("/owner/error-audit-logs/clear", data={"confirm_clear": "no"})
        assert resp.status_code == 302
        clear.assert_not_called()

    def test_clear_success_clamps_days(self, client_owner):
        with (
            _ctx(),
            patch("services.logging_core.LoggingCore.clear_all_error_logs", return_value=2) as clear,
            patch("services.logging_core.LoggingCore.log_audit") as audit,
        ):
            resp = client_owner.post(
                "/owner/error-audit-logs/clear",
                data={"confirm_clear": "DELETE ERROR LOGS", "days": "0"},
            )
        assert resp.status_code == 302
        assert clear.call_args.kwargs["cutoff"] is not None
        audit.assert_called_once()

    def test_clear_exception(self, client_owner):
        with (
            _ctx(),
            patch(
                "services.logging_core.LoggingCore.clear_all_error_logs",
                side_effect=RuntimeError("down"),
            ),
        ):
            resp = client_owner.post(
                "/owner/error-audit-logs/clear",
                data={"confirm_clear": "DELETE ERROR LOGS"},
            )
        assert resp.status_code == 302


class TestBusinessAuditExport:
    def test_export_with_filters_and_rows(self, client_owner):
        log = MagicMock()
        log.id = 1
        log.tenant_id = 1
        log.user_id = 2
        log.action = "create"
        log.table_name = "sales"
        log.record_id = 3
        log.ip_address = "1.2.3.4"
        log.created_at = datetime(2024, 1, 1)
        log.changes = {"a": 1}
        log_no_date = MagicMock()
        log_no_date.id = 2
        log_no_date.tenant_id = None
        log_no_date.user_id = None
        log_no_date.action = "update"
        log_no_date.table_name = "users"
        log_no_date.record_id = None
        log_no_date.ip_address = None
        log_no_date.created_at = None
        log_no_date.changes = None

        q = MagicMock()
        q.filter_by.return_value = q
        q.filter.return_value = q
        q.order_by.return_value = q
        q.limit.return_value = q
        q.all.return_value = [log, log_no_date]
        q_cls = MagicMock()
        q_cls.query = q

        class _ComparableColumn:
            def __ge__(self, other):
                return "ge"

            def __le__(self, other):
                return "le"

            def desc(self):
                return "desc"

        q_cls.created_at = _ComparableColumn()

        with (
            _ctx(),
            patch("models.AuditLog", q_cls),
            patch("services.logging_core.LoggingCore.log_audit") as audit,
        ):
            resp = client_owner.get(
                "/owner/audit-logs/export?action=create&tenant_id=1&from_date=2024-01-01&to_date=2024-12-31"
            )
        assert resp.status_code == 200
        assert resp.mimetype.startswith("text/csv")
        assert b"create" in resp.data
        audit.assert_called_once()

    def test_export_no_filters(self, client_owner):
        q = MagicMock()
        q.filter_by.return_value = q
        q.filter.return_value = q
        q.order_by.return_value = q
        q.limit.return_value = q
        q.all.return_value = []
        q_cls = MagicMock()
        q_cls.query = q
        with (
            _ctx(),
            patch("models.AuditLog", q_cls),
            patch("services.logging_core.LoggingCore.log_audit"),
        ):
            assert client_owner.get("/owner/audit-logs/export").status_code == 200
