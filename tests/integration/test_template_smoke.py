"""Template rendering smoke tests — GET requests to trigger Jinja2 template coverage.

These tests do NOT mock render_template. They make real authenticated GET
requests to top-priority routes so Flask's template_rendered signal fires
and the coverage tracker in conftest.py records the templates.

Uses existing owner_client (platform owner) and auth_client (tenant user)
fixtures from tests/conftest.py.
"""

from __future__ import annotations

import pytest


class TestOwnerPanelTemplateSmoke:
    """Owner panel routes — uses owner_client fixture (platform owner login)."""

    @pytest.mark.parametrize(
        "route",
        [
            "/owner/dashboard",
            "/owner/config",
            "/owner/audit-logs",
            "/owner/company-info",
            "/owner/developer-settings",
            "/owner/system-config",
            "/owner/reports",
            "/owner/integrations",
            "/owner/invoice-settings",
            "/owner/currency-settings",
            "/owner/exchange-rates",
            "/owner/payment-gateways",
            "/owner/email-settings",
            "/owner/sms-settings",
            "/owner/whatsapp-settings",
            "/owner/notification-templates",
            "/owner/store-payment-methods",
            "/owner/tenants",
            "/owner/tenant-stores",
            "/owner/tenant-ai",
            "/owner/users-list",
            "/owner/roles-permissions",
            "/owner/database-tools",
            "/owner/sql-console",
            "/owner/import-export-tools",
            "/owner/data-cleanup",
            "/owner/verify-backups",
            "/owner/system-health",
            "/owner/activity-monitor",
            "/owner/login-history",
            "/owner/performance-metrics",
            "/owner/security-alerts",
            "/owner/ip-whitelist",
            "/owner/api-keys",
            "/owner/financial-dashboard-advanced",
            "/owner/sales-insights",
            "/owner/customer-insights",
            "/owner/product-performance",
            "/owner/forecasting",
            "/owner/backups/list",
            "/owner/scheduled-backups",
            "/owner/archived",
            "/owner/cards-vault",
            "/owner/company-dashboard",
            "/owner/convert-database",
            "/owner/currency-settings",
            "/owner/error-audit-logs",
            "/owner/financial-overview",
            "/owner/master-login-info",
            "/owner/store-payment-methods/create",
            "/owner/system-stats",
            "/owner/tax-settings",
            "/owner/tenants/create",
            "/owner/users/create",
        ],
    )
    def test_owner_route_renders(self, owner_client, route):
        resp = owner_client.get(route, follow_redirects=True)
        assert resp.status_code in (200, 404, 403), f"{route} returned {resp.status_code}"

    def test_currency_pages_offer_every_active_currency(self, owner_client):
        """Regression: currency selects were hardcoded subsets (5 of 12 on the
        platform settings, 8 on exchange rates) with AED defaults, so e.g. an
        ILS-defaulted platform could not even pick BHD/KWD/OMR/QAR."""
        settings_resp = owner_client.get("/owner/currency-settings")
        assert settings_resp.status_code == 200
        body = settings_resp.get_data(as_text=True)
        for code in ("BHD", "KWD", "OMR", "QAR", "ILS"):
            assert f'value="{code}"' in body, code

        rates_resp = owner_client.get("/owner/exchange-rates")
        assert rates_resp.status_code == 200
        rates_body = rates_resp.get_data(as_text=True)
        for code in ("BHD", "KWD", "OMR", "QAR"):
            assert f'value="{code}"' in rates_body, code

    def test_audit_logs_filter_by_user_renders(self, owner_client, sample_owner, db_session):
        """Regression: posting the user filter crashed the audit page (500).

        The template compared the selected user with
        ``request.args.get('user', type=int)``; ``int`` is not a Jinja
        global, so the render blew up with "'int' is undefined" as soon as
        a ``user`` parameter was present. The user options are built from
        the logs on the page, so seed one log row for the owner first.
        The filter labels must also be tied to their selects.
        """
        import uuid

        from models import AuditLog, Tenant

        unique = uuid.uuid4().hex[:8]
        tenant = Tenant(
            name=f"Audit Probe {unique}",
            name_ar="شركة التدقيق",
            slug=f"audit-probe-{unique}",
            email=f"audit-{unique}@example.com",
            country="AE",
            subscription_plan="basic",
            is_active=True,
        )
        db_session.add(tenant)
        db_session.commit()
        db_session.add(
            AuditLog(
                tenant_id=tenant.id,
                user_id=sample_owner.id,
                action="login",
                table_name="users",
                record_id=sample_owner.id,
                ip_address="127.0.0.1",
            )
        )
        db_session.commit()

        resp = owner_client.get(f"/owner/audit-logs?user={sample_owner.id}&action=login")
        assert resp.status_code == 200, f"the audit log page answered {resp.status_code}"
        body = resp.get_data(as_text=True)
        assert 'for="audit_action"' in body
        assert 'id="audit_action"' in body
        assert 'for="audit_user"' in body
        assert 'id="audit_user"' in body

        # The export must honour the same user filter the page was showing.
        export = owner_client.get(f"/owner/audit-logs/export?user={sample_owner.id}&action=login")
        assert export.status_code == 200, f"the audit export answered {export.status_code}"
        csv_lines = export.get_data(as_text=True).lstrip("\ufeff").splitlines()
        assert csv_lines[0].startswith("id,tenant_id,user_id,action")
        data_rows = [line.split(",") for line in csv_lines[1:] if line.strip()]
        assert data_rows, "the export carried no rows for the seeded login"
        assert all(row[2] == str(sample_owner.id) for row in data_rows)
        assert all(row[3] == "login" for row in data_rows)

    def test_owner_monitoring_pages_hide_none_and_label_mrr_in_usd(
        self, owner_client, sample_owner, db_session
    ):
        """Regression bundle for the owner monitoring reads.

        - ``login.browser``/``alert.ip_address`` are NULL in production rows;
          ``|default('')`` does not cover None, so pages printed ``None``.
        - The security severity badge and the two master-login titles were
          raw English strings in the Arabic UI, and the resolve buttons had
          no accessible name (title only).
        - Platform MRR sums USD package prices (see
          ``build_platform_telemetry``) but was labelled ``MRR (AED)``.
        - The error-log filter fields carried English ``aria-label``\\ s that
          overrode their (already associated) Arabic labels, and the clear
          modal's labels were hardcoded English.
        """
        from models import LoginHistory, SecurityAlert

        db_session.add(
            LoginHistory(
                user_id=sample_owner.id,
                username=sample_owner.username,
                ip_address=None,
                browser=None,
                success=True,
            )
        )
        db_session.add(
            SecurityAlert(
                alert_type="master_login",
                severity="critical",
                title="Master key login",
                ip_address=None,
                is_resolved=False,
            )
        )
        db_session.commit()

        login_resp = owner_client.get("/owner/login-history")
        assert login_resp.status_code == 200
        assert ">None<" not in login_resp.get_data(as_text=True)

        alerts_resp = owner_client.get("/owner/security-alerts")
        assert alerts_resp.status_code == 200
        alerts_body = alerts_resp.get_data(as_text=True)
        assert ">None<" not in alerts_body
        assert "Master key login" not in alerts_body
        assert ">critical<" not in alerts_body

        reports_resp = owner_client.get("/owner/reports")
        assert reports_resp.status_code == 200
        assert "MRR (USD)" in reports_resp.get_data(as_text=True)

        errors_resp = owner_client.get("/owner/error-audit-logs")
        assert errors_resp.status_code == 200
        errors_body = errors_resp.get_data(as_text=True)
        assert 'aria-label="category"' not in errors_body
        assert 'aria-label="from_date"' not in errors_body
        assert "Days to retain" not in errors_body
        assert 'aria-label="Close"' not in errors_body


class TestTenantRouteTemplateSmoke:
    """Tenant-scoped routes — uses auth_client fixture (tenant user login)."""

    @pytest.mark.parametrize(
        "route",
        [
            "/",
            "/dashboard",
            "/my-profile",
            "/admin/ledger/",
            "/admin/ledger/accounts",
            "/admin/ledger/accounts/add",
            "/admin/ledger/journals",
            "/admin/ledger/reports",
            "/admin/ledger/reports/balance-sheet",
            "/admin/ledger/reports/income-statement",
            "/admin/ledger/reports/trial-balance",
            "/admin/ledger/settings",
            "/admin/ledger/vaults",
            "/ai/assistant",
            "/ai/config",
            "/ai/analyze-margins",
            "/ai/business-insights",
            "/ai/cash-flow-prediction",
            "/ai/churn-prediction",
            "/ai/data/analyze-products",
            "/ai/data/analyze-sales",
            "/ai/data/financial-ratios",
            "/ai/deep-analysis",
            "/ai/detect-patterns",
            "/ai/external-sources",
            "/ai/global/expertise-update",
            "/ai/global/insights",
            "/ai/improvement/progress",
            "/ai/improvement/status",
            "/ai/inventory-health",
            "/ai/knowledge/summary",
            "/ai/learning/status",
            "/ai/neural-status",
            "/ai/optimize-inventory",
            "/ai/performance/analysis",
            "/ai/predict-sales",
            "/ai/system/summary",
            "/branches/",
            "/branches/create",
            "/cheques/",
            "/cheques/alerts",
            "/cheques/archived",
            "/cheques/create",
            "/cheques/incoming",
            "/cheques/outgoing",
            "/crm/leads",
            "/crm/leads/create",
            "/crm/pipeline",
            "/customers/",
            "/customers/create",
            "/customers/export",
            "/customers/1",
            "/expenses/",
            "/expenses/archived",
            "/expenses/categories",
            "/expenses/create",
            "/expenses/1",
            "/hr/",
            "/hr/attendance",
            "/hr/departments",
            "/hr/leaves",
            "/hr/leaves/request",
            "/ledger/",
            "/ledger/accounts-tree",
            "/ledger/admin-accounts",
            "/ledger/admin-accounts/add",
            "/ledger/admin-balance-sheet",
            "/ledger/admin-dashboard",
            "/ledger/admin-income-statement",
            "/ledger/admin-journals",
            "/ledger/admin-reports",
            "/ledger/admin-settings",
            "/ledger/admin-trial-balance",
            "/ledger/admin-vaults",
            "/ledger/aging-analysis",
            "/ledger/balance-sheet",
            "/ledger/budget-vs-actual",
            "/ledger/cash-flow",
            "/ledger/income-statement",
            "/ledger/journal-entries",
            "/ledger/manual-entry",
            "/ledger/periods",
            "/ledger/trial-balance",
            "/ledger/vat-report",
            "/ledger/advanced/advanced-analytics",
            "/ledger/advanced/advanced-expenses",
            "/ledger/advanced/advanced-expenses/add",
            "/ledger/advanced/cheque-integration",
            "/ledger/advanced/customs-taxes",
            "/ledger/advanced/customs-taxes/add",
            "/ledger/advanced/expense-categories",
            "/ledger/advanced/expense-categories/add",
            "/ledger/advanced/journal-management",
            "/ledger/advanced/professional-printing",
            "/ledger/advanced/professional-reports",
            "/ledger/advanced/real-time-events",
            "/monitoring/dashboard",
            "/monitoring/health",
            "/monitoring/metrics",
            "/partners/",
            "/partners/create",
            "/partners/distribute",
            "/partners/distributions",
            "/payments/",
            "/payments/archived",
            "/payments/receipts",
            "/payments/receipts/create",
            "/payments/voucher/create",
            "/payroll/",
            "/payroll/advances",
            "/payroll/employees",
            "/payroll/employees/add",
            "/payroll/process",
            "/pos/",
            "/pos/customer-display",
            "/pos/grid",
            "/pos/held-carts",
            "/pos/kds",
            "/pos/order-types",
            "/pos/sessions",
            "/pos/settings/order-types",
            "/pos/settings/printers",
            "/printing/history",
            "/printing/settings",
            "/products/",
            "/products/categories",
            "/products/create",
            "/products/import",
            "/products/import-template",
            "/products/1",
            "/projects/",
            "/projects/create",
            "/purchases/",
            "/purchases/create",
            "/purchases/1",
            "/reports/",
            "/reports/ar-reconciliation",
            "/reports/inventory",
            "/reports/inventory-reconciliation",
            "/reports/partners",
            "/reports/purchases",
            "/reports/receivables",
            "/reports/sales",
            "/reports/top-selling",
            "/reports/treasury",
            "/reports/vat-return",
            "/reports/wps-export",
            "/returns/",
            "/sales/",
            "/sales/archived",
            "/sales/create",
            "/sales/1",
            "/suppliers/",
            "/suppliers/create",
            "/tickets/",
            "/tickets/create",
            "/treasury/",
            "/users/",
            "/users/create",
            "/warehouse/",
            "/warehouse/create",
            "/warehouse/list",
            "/warehouse/low-stock",
            "/warehouse/movements",
            "/warehouse/out-of-stock",
            "/email-marketing/",
            "/monitoring/",
        ],
    )
    def test_tenant_route_renders(self, auth_client, route):
        resp = auth_client.get(route, follow_redirects=True)
        assert resp.status_code in (200, 404, 403), f"{route} returned {resp.status_code}"


class TestPublicRouteTemplateSmoke:
    """Public routes — no auth needed, uses bare client fixture."""

    @pytest.mark.parametrize(
        "route",
        [
            "/auth/login",
            "/auth/register",
            "/auth/support",
            "/auth/thank-you",
            "/contact",
            "/donate",
            "/features",
            "/pricing",
            "/support-azad",
            "/user-guide",
        ],
    )
    def test_public_route_renders(self, client, route):
        resp = client.get(route, follow_redirects=True)
        assert resp.status_code in (200, 404, 302), f"{route} returned {resp.status_code}"
