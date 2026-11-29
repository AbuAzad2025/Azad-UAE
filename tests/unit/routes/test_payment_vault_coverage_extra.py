"""Focused coverage for routes/payment_vault.py owner decision endpoints.

Targets the branches the routes slice still misses: donation approve/reject,
purchase activation (fresh + already-activated + failure), package toggle
(open/locked/failure) and the vault settings GET/POST paths (including the
numeric-field and GL-mapping fallbacks).

All tests go through the Flask test client; only the DB/service boundaries are
mocked, exactly like the other payment-vault coverage files.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from werkzeug.datastructures import MultiDict


@pytest.fixture(autouse=True)
def _patch_db(mock_db):
    pass


@pytest.fixture
def unlocked_client(app_factory, bypass_owner_auth):
    """Owner client whose vault is present, unlocked and accessible."""
    from routes.payment_vault import payment_vault_bp

    app = app_factory(payment_vault_bp)
    vault = MagicMock()
    vault.id = 1
    vault.tenant_id = None
    vault.is_locked = False
    vault.is_vault_accessible.return_value = True
    for attribute in (
        "nowpayments_api_key",
        "nowpayments_ipn_secret",
        "bitcoin_address",
        "ethereum_address",
        "usdt_address",
        "paypal_business_email",
        "paypal_client_id",
        "paypal_client_secret",
        "paypal_mode",
        "bank_name",
        "bank_account_name",
        "bank_account_number",
        "bank_iban",
        "bank_swift_code",
        "bank_branch",
        "bank_country",
        "bank_currency",
        "stripe_publishable_key",
        "stripe_secret_key",
        "stripe_webhook_secret",
        "donation_title_ar",
        "donation_title_en",
        "donation_intro_ar",
        "donation_intro_en",
        "donation_debit_account",
        "donation_credit_account",
        "auto_lock_minutes",
        "max_failed_attempts",
    ):
        setattr(vault, attribute, "")
    vault.min_donation_amount = 1.0
    vault.max_donation_amount = 1000.0
    vault.daily_limit = 5000.0
    vault.donations_enabled = False
    vault.donation_page_enabled = False
    vault.auto_lock_minutes = 30
    vault.max_failed_attempts = 3

    with (
        patch("routes.payment_vault._get_vault_for_current_tenant", return_value=vault),
        patch("routes.payment_vault.render_template", return_value="ok"),
    ):
        yield app.test_client(), vault


def _flashes(client):
    with client.session_transaction() as session:
        return [entry[1] for entry in session.get("_flashes", [])]


def _donation(**kwargs):
    donation = MagicMock()
    donation.id = kwargs.get("id", 5)
    donation.status = kwargs.get("status", "pending")
    donation.amount_usd = kwargs.get("amount_usd", 25)
    return donation


def _purchase(**kwargs):
    purchase = MagicMock()
    purchase.id = kwargs.get("id", 9)
    purchase.activation_status = kwargs.get("activation_status", "pending")
    purchase.activation_date = kwargs.get("activation_date")
    purchase.payment_status = kwargs.get("payment_status", "pending")
    purchase.tenant_id = kwargs.get("tenant_id", 1)
    purchase.package_id = kwargs.get("package_id", 2)
    purchase.customer_email = kwargs.get("customer_email", "buyer@example.com")
    purchase.payment_details = kwargs.get("payment_details", {"duration_type": "annual"})
    purchase.expiry_date = None
    return purchase


class TestDonationApproveReject:
    def test_approve_completes_donation_and_audits(self, unlocked_client, mocker):
        client, _ = unlocked_client
        donation = _donation()
        lookup = mocker.patch(
            "routes.payment_vault.VaultQueryService.get_platform_donation_or_404",
            return_value=donation,
        )
        complete = mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")
        audit = mocker.patch("routes.payment_vault.LoggingCore.log_audit")

        resp = client.post("/payment-vault/donation/5/approve")

        assert resp.status_code == 302
        assert "/donations" in resp.headers["Location"]
        lookup.assert_called_once_with(5, None)
        complete.assert_called_once_with(donation, source="owner_override", owner_override=True)
        audit.assert_called_once()
        assert any("قبول" in message for message in _flashes(client))

    def test_approve_failure_flashes_safe_error(self, unlocked_client, mocker):
        client, _ = unlocked_client
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_platform_donation_or_404",
            return_value=_donation(),
        )
        mocker.patch("routes.payment_vault.LoggingCore.log_audit")
        mocker.patch(
            "services.donation_gl_service.DonationGLService.complete_donation",
            side_effect=RuntimeError("ledger exploded"),
        )

        resp = client.post("/payment-vault/donation/5/approve")

        assert resp.status_code == 302
        messages = _flashes(client)
        assert any("خطأ" in message for message in messages)
        assert all("ledger exploded" not in message for message in messages)

    def test_reject_marks_donation_failed(self, unlocked_client, mocker):
        client, _ = unlocked_client
        donation = _donation()
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_platform_donation_or_404",
            return_value=donation,
        )
        audit = mocker.patch("routes.payment_vault.LoggingCore.log_audit")

        resp = client.post("/payment-vault/donation/5/reject")

        assert resp.status_code == 302
        assert donation.status == "failed"
        audit.assert_called_once()
        assert any("رفض" in message for message in _flashes(client))

    def test_reject_failure_flashes_safe_error(self, unlocked_client, mocker):
        client, _ = unlocked_client
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_platform_donation_or_404",
            return_value=_donation(),
        )
        mocker.patch(
            "routes.payment_vault.LoggingCore.log_audit",
            side_effect=RuntimeError("audit down"),
        )

        resp = client.post("/payment-vault/donation/5/reject")

        assert resp.status_code == 302
        messages = _flashes(client)
        assert any("خطأ" in message for message in messages)
        assert all("audit down" not in message for message in messages)


class TestPurchaseActivation:
    def test_fresh_activation_provisions_package(self, unlocked_client, mocker):
        client, _ = unlocked_client
        purchase = _purchase()
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_purchase_or_404",
            return_value=purchase,
        )
        activate = mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package")
        mocker.patch(
            "routes.payment_vault.VaultQueryService.find_purchase_donation_by_email",
            return_value=None,
        )

        resp = client.post("/payment-vault/purchase/9/activate")

        assert resp.status_code == 302
        assert "/purchase/9" in resp.headers["Location"]
        assert purchase.activation_status == "activated"
        assert purchase.payment_status == "completed"
        assert purchase.activation_date is not None
        activate.assert_called_once_with(
            tenant_id=1,
            package_id=2,
            duration_type="annual",
            purchase_id=9,
            owner_override=True,
        )
        assert any("تفعيل" in message for message in _flashes(client))

    def test_reactivation_syncs_flags_without_rewriting_date(self, unlocked_client, mocker):
        client, _ = unlocked_client
        original_date = "2026-01-01T00:00:00+00:00"
        purchase = _purchase(activation_status="activated", activation_date=original_date)
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_purchase_or_404",
            return_value=purchase,
        )
        activate = mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package")
        sync = mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.sync_tenant_package_flags")
        donation = _donation(status="completed")
        complete = mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")
        mocker.patch(
            "routes.payment_vault.VaultQueryService.find_purchase_donation_by_email",
            return_value=donation,
        )

        resp = client.post("/payment-vault/purchase/9/activate")

        assert resp.status_code == 302
        assert purchase.activation_date == original_date
        sync.assert_called_once_with(1)
        activate.assert_not_called()
        complete.assert_not_called()

    def test_fresh_activation_completes_linked_donation(self, unlocked_client, mocker):
        client, _ = unlocked_client
        purchase = _purchase()
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_purchase_or_404",
            return_value=purchase,
        )
        mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package")
        donation = _donation()
        complete = mocker.patch("services.donation_gl_service.DonationGLService.complete_donation")
        mocker.patch(
            "routes.payment_vault.VaultQueryService.find_purchase_donation_by_email",
            return_value=donation,
        )

        resp = client.post("/payment-vault/purchase/9/activate")

        assert resp.status_code == 302
        complete.assert_called_once_with(donation, source="owner_override", owner_override=True)

    def test_activation_without_tenant_skips_provisioning(self, unlocked_client, mocker):
        client, _ = unlocked_client
        purchase = _purchase(tenant_id=None, package_id=None)
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_purchase_or_404",
            return_value=purchase,
        )
        activate = mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package")
        mocker.patch(
            "routes.payment_vault.VaultQueryService.find_purchase_donation_by_email",
            return_value=None,
        )

        resp = client.post("/payment-vault/purchase/9/activate")

        assert resp.status_code == 302
        assert purchase.activation_status == "activated"
        assert purchase.payment_status == "completed"
        assert purchase.activation_date is not None
        activate.assert_not_called()

    def test_activation_failure_flashes_safe_error(self, unlocked_client, mocker):
        client, _ = unlocked_client
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_purchase_or_404",
            return_value=_purchase(),
        )
        mocker.patch(
            "services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package",
            side_effect=RuntimeError("provision down"),
        )

        resp = client.post("/payment-vault/purchase/9/activate")

        assert resp.status_code == 302
        messages = _flashes(client)
        assert any("خطأ" in message for message in messages)
        assert all("provision down" not in message for message in messages)


class TestPackageToggle:
    def test_toggle_flips_active_flag_and_audits(self, unlocked_client, mocker):
        client, _ = unlocked_client
        package = MagicMock()
        package.is_active = True
        package.name_ar = "باقة"
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_package_or_404",
            return_value=package,
        )
        audit = mocker.patch("routes.payment_vault.LoggingCore.log_audit")

        resp = client.post("/payment-vault/package/2/toggle")

        assert resp.status_code == 200
        assert package.is_active is False
        assert resp.get_json()["success"] is True
        audit.assert_called_once()
        assert audit.call_args.kwargs["changes"] == {"is_active": False}

    def test_toggle_reactivates_inactive_package(self, unlocked_client, mocker):
        client, _ = unlocked_client
        package = MagicMock()
        package.is_active = False
        package.name_ar = "باقة"
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_package_or_404",
            return_value=package,
        )
        mocker.patch("routes.payment_vault.LoggingCore.log_audit")

        resp = client.post("/payment-vault/package/2/toggle")

        assert resp.status_code == 200
        assert package.is_active is True
        assert resp.get_json()["success"] is True

    def test_toggle_locked_vault_is_403(self, app_factory, bypass_owner_auth, mocker):
        from routes.payment_vault import payment_vault_bp

        app = app_factory(payment_vault_bp)
        locked = MagicMock()
        locked.is_locked = True
        locked.is_vault_accessible.return_value = False
        # A locked vault makes the before_request gate redirect to unlock, so
        # exercise the route's own guard inside a request context directly.
        from flask import request

        from routes.payment_vault import toggle_package_status

        with (
            patch("routes.payment_vault._get_vault_for_current_tenant", return_value=locked),
            app.test_request_context("/payment-vault/package/2/toggle", method="POST"),
        ):
            assert request.method == "POST"
            response, status = toggle_package_status(2)
        assert status == 403
        assert response.get_json()["success"] is False

    def test_toggle_failure_returns_500(self, unlocked_client, mocker):
        client, _ = unlocked_client
        package = MagicMock()
        package.is_active = True
        package.name_ar = "باقة"
        mocker.patch(
            "routes.payment_vault.VaultQueryService.get_package_or_404",
            return_value=package,
        )
        mocker.patch(
            "routes.payment_vault.LoggingCore.log_audit",
            side_effect=RuntimeError("audit down"),
        )

        resp = client.post("/payment-vault/package/2/toggle")

        assert resp.status_code == 500
        assert resp.get_json()["success"] is False


class TestVaultSettings:
    def test_settings_get_renders_form(self, unlocked_client):
        client, _ = unlocked_client

        resp = client.get("/payment-vault/settings")

        assert resp.status_code == 200

    def test_settings_post_updates_fields_and_audits(self, unlocked_client, mocker):
        client, vault = unlocked_client
        audit = mocker.patch("routes.payment_vault.PaymentLog.log_action")
        account = mocker.patch(
            "routes.payment_vault.GLService.get_account_code_for_concept",
            return_value="1120",
        )

        resp = client.post(
            "/payment-vault/settings",
            data={
                "bank_name": "Bank AE",
                "bank_iban": "AE070331234567890123456",
                "min_donation_amount": "10",
                "max_donation_amount": "5000",
                "daily_limit": "9000",
                "donations_enabled": "on",
                "donation_debit_account": " 1120 ",
                "donation_credit_account": " 4500 ",
                "auto_lock_minutes": "45",
                "max_failed_attempts": "7",
            },
        )

        assert resp.status_code == 302
        assert "/settings" in resp.headers["Location"]
        assert vault.bank_name == "Bank AE"
        assert vault.bank_iban == "AE070331234567890123456"
        assert vault.min_donation_amount == 10.0
        assert vault.max_donation_amount == 5000.0
        assert vault.daily_limit == 9000.0
        assert vault.donations_enabled is True
        assert vault.donation_page_enabled is False
        assert vault.donation_debit_account == "1120"
        assert vault.donation_credit_account == "4500"
        assert vault.auto_lock_minutes == 45
        assert vault.max_failed_attempts == 7
        assert vault.updated_at is not None
        audit.assert_called_once()
        assert account.call_count == 2
        assert any("تحديث" in message for message in _flashes(client))

    def test_settings_post_invalid_numbers_fall_back(self, unlocked_client, mocker):
        client, vault = unlocked_client
        mocker.patch("routes.payment_vault.PaymentLog.log_action")
        from services.gl_account_resolver import GLMappingError

        mapping_error = GLMappingError(
            tenant_id=1,
            concept_code="BANK",
            branch_id=None,
            issue="no mapping",
        )
        mocker.patch(
            "routes.payment_vault.GLService.get_account_code_for_concept",
            side_effect=mapping_error,
        )

        resp = client.post(
            "/payment-vault/settings",
            data={
                "min_donation_amount": "not-a-number",
                "max_donation_amount": "",
                "daily_limit": "bad",
                "donation_debit_account": "",
                "donation_credit_account": "",
                "auto_lock_minutes": "not-an-int",
                "max_failed_attempts": "",
            },
        )

        assert resp.status_code == 302
        assert vault.min_donation_amount == 1.0
        assert vault.max_donation_amount == 1000.0
        assert vault.daily_limit == 5000.0
        assert vault.donation_debit_account == "1120"
        assert vault.donation_credit_account == "4500"
        assert vault.auto_lock_minutes == 30
        assert vault.max_failed_attempts == 3

    def test_settings_locked_vault_redirects(self, app_factory, bypass_owner_auth, mocker):
        from routes.payment_vault import payment_vault_bp

        app = app_factory(payment_vault_bp)
        locked = MagicMock()
        locked.is_locked = True
        locked.is_vault_accessible.return_value = False
        with (
            patch("routes.payment_vault._get_vault_for_current_tenant", return_value=locked),
            patch("routes.payment_vault.render_template", return_value="ok"),
        ):
            resp = app.test_client().get("/payment-vault/settings")
        assert resp.status_code == 302
        assert "/unlock" in resp.headers["Location"]

    def test_settings_route_guard_redirects_when_before_request_is_bypassed(self, app_factory, bypass_owner_auth):
        from routes.payment_vault import payment_vault_bp, settings

        app = app_factory(payment_vault_bp)
        locked = MagicMock()
        locked.is_locked = True
        locked.is_vault_accessible.return_value = False
        with (
            patch("routes.payment_vault._get_vault_for_current_tenant", return_value=locked),
            app.test_request_context("/payment-vault/settings"),
        ):
            resp = settings()
        assert resp.status_code == 302
        assert "unlock" in resp.headers["Location"]


class TestVaultHelpers:
    def test_webhook_event_id_edge_cases(self, app_factory):
        from routes.payment_vault import _webhook_event_id

        app = app_factory()
        with app.app_context():
            assert _webhook_event_id("nowpayments", None) is None
            assert _webhook_event_id("nowpayments", {}) is None
            assert _webhook_event_id("nowpayments", {"payment_id": "p"}) is None
            assert _webhook_event_id("nowpayments", {"payment_status": "finished"}) is None
            assert _webhook_event_id("nowpayments", {"payment_id": "p", "payment_status": "finished"}) == "p:finished"
            assert _webhook_event_id("stripe", {}) is None
            assert _webhook_event_id("stripe", {"id": "evt_1"}) == "evt_1"

    def test_client_payment_details_validation(self, app_factory):
        from routes.payment_vault import _client_payment_details

        app = app_factory()
        with app.test_request_context("/"):
            assert _client_payment_details(None) == (None, None)
            assert _client_payment_details("") == (None, None)
            cleaned, error = _client_payment_details("not-a-dict")
            assert cleaned is None and error[1] == 400
            cleaned, error = _client_payment_details({"evil": 1})
            assert cleaned is None and error[1] == 400
            cleaned, error = _client_payment_details({"note": {"nested": 1}})
            assert cleaned is None and error[1] == 400
            cleaned, error = _client_payment_details(
                {"note": None, "reference": 5, "currency": "USD", "bank_name": "B" * 300}
            )
            assert error is None
            assert cleaned["note"] is None
            assert cleaned["reference"] == 5
            assert cleaned["currency"] == "USD"
            assert len(cleaned["bank_name"]) == 200

    def test_duration_type_normalisation(self, app_factory):
        from routes.payment_vault import _validated_duration_type

        app = app_factory()
        with app.app_context():
            assert _validated_duration_type(None) == "monthly"
            assert _validated_duration_type("") == "monthly"
            assert _validated_duration_type("yearly") == "annual"
            assert _validated_duration_type("PERPETUAL") == "lifetime"
            assert _validated_duration_type("bogus") is None

    def test_idempotency_without_validated_api_key(self, app_factory):
        from routes.payment_vault import _check_idempotency_key

        app = app_factory()
        with app.test_request_context(
            "/payment-vault/api/purchase", method="POST", headers={"Idempotency-Key": "k"}, json={}
        ):
            _, status = _check_idempotency_key(endpoint="payment_vault.api_create_purchase")
        assert status == 403

    def test_api_key_invalid_scope_is_refused(self, app_factory, mocker):
        from routes.payment_vault import _validate_api_key

        key = MagicMock(service="payment_vault", tenant_id=1, scope="admin")
        mocker.patch("routes.payment_vault.VaultQueryService.find_active_api_key", return_value=key)
        app = app_factory()
        with app.test_request_context("/", headers={"X-API-Key": "write-key"}):
            _, status = _validate_api_key()
        assert status == 403

    def test_api_key_usage_tracking_failure_is_non_fatal(self, app_factory, mocker):
        from routes.payment_vault import _validate_api_key

        key = MagicMock(service="payment_vault", tenant_id=1, scope="write", usage_count=0)
        mocker.patch("routes.payment_vault.VaultQueryService.find_active_api_key", return_value=key)
        mocker.patch("routes.payment_vault.atomic_transaction", side_effect=RuntimeError("track down"))
        app = app_factory()
        with app.test_request_context("/", headers={"X-API-Key": "write-key"}):
            assert _validate_api_key() is None


class TestUnlockAndCreateVault:
    def test_unlock_empty_password_is_refused(self, unlocked_client, mocker):
        client, _ = unlocked_client
        mocker.patch("routes.payment_vault.VaultQueryService.assert_unlock_permitted")
        resp = client.post("/payment-vault/unlock", data={"vault_password": "   "})
        assert resp.status_code == 200
        assert any("كلمة مرور" in message for message in _flashes(client))

    def test_unlock_bad_password_after_lockout_flashes(self, unlocked_client, mocker):
        client, vault = unlocked_client
        mocker.patch("routes.payment_vault.VaultQueryService.assert_unlock_permitted")
        vault.unlock_vault.return_value = False
        vault.is_locked_out.return_value = True
        resp = client.post("/payment-vault/unlock", data={"vault_password": "wrong"})
        assert resp.status_code == 200
        assert any("قفل" in message for message in _flashes(client))

    def test_create_vault_existing_vault_redirects(self, unlocked_client):
        client, _ = unlocked_client
        resp = client.post("/payment-vault/create", data={"confirm_create": "1", "vault_password": "longenough1"})
        assert resp.status_code == 302

    def test_create_vault_requires_confirmation(self, app_factory, bypass_owner_auth):
        from routes.payment_vault import payment_vault_bp

        app = app_factory(payment_vault_bp)
        with (
            patch("routes.payment_vault._get_vault_for_current_tenant", return_value=None),
            patch("routes.payment_vault.render_template", return_value="ok"),
        ):
            resp = app.test_client().post("/payment-vault/create", data={"vault_password": "longenough1"})
        assert resp.status_code == 200

    def test_create_vault_rejects_short_password(self, app_factory, bypass_owner_auth):
        from routes.payment_vault import payment_vault_bp

        app = app_factory(payment_vault_bp)
        with (
            patch("routes.payment_vault._get_vault_for_current_tenant", return_value=None),
            patch("routes.payment_vault.render_template", return_value="ok"),
        ):
            resp = app.test_client().post(
                "/payment-vault/create", data={"confirm_create": "1", "vault_password": "short"}
            )
        assert resp.status_code == 200

    def test_create_vault_success_creates_and_logs(self, app_factory, bypass_owner_auth, mocker):
        from routes.payment_vault import payment_vault_bp

        app = app_factory(payment_vault_bp)
        audit = mocker.patch("routes.payment_vault.PaymentLog.log_action")
        with patch("routes.payment_vault._get_vault_for_current_tenant", return_value=None):
            resp = app.test_client().post(
                "/payment-vault/create", data={"confirm_create": "1", "vault_password": "longenough1"}
            )
        assert resp.status_code == 302
        assert audit.call_args.kwargs["action"] == "vault_created"


@pytest.fixture
def locked_route_app(app_factory, bypass_owner_auth):
    """App whose vault is locked; route functions are called directly so the
    blueprint's before_request redirect cannot pre-empt their own guard."""
    from routes.payment_vault import payment_vault_bp

    app = app_factory(payment_vault_bp)
    vault = MagicMock()
    vault.id = 1
    vault.tenant_id = None
    vault.is_locked = True
    vault.is_vault_accessible.return_value = False
    with patch("routes.payment_vault._get_vault_for_current_tenant", return_value=vault):
        yield app, vault


class TestLockedVaultRouteGuards:
    @pytest.mark.parametrize(
        ("endpoint_name", "path", "method", "kwargs", "expected"),
        [
            ("dashboard", "/payment-vault/dashboard", "GET", {}, 302),
            ("donations", "/payment-vault/donations", "GET", {}, 302),
            ("packages_management", "/payment-vault/packages-management", "GET", {}, 302),
            ("create_package", "/payment-vault/package/create", "POST", {}, 302),
            ("edit_package", "/payment-vault/package/1/edit", "GET", {"package_id": 1}, 302),
            ("delete_package", "/payment-vault/package/1/delete", "POST", {"package_id": 1}, 403),
            ("reports", "/payment-vault/reports", "GET", {}, 302),
            ("cards", "/payment-vault/cards", "GET", {}, 302),
            ("decrypt_card", "/payment-vault/card/1/decrypt", "POST", {"card_id": 1}, 403),
            ("change_password", "/payment-vault/change-password", "GET", {}, 302),
            ("view_purchases", "/payment-vault/purchases", "GET", {}, 302),
            ("purchase_detail", "/payment-vault/purchase/1", "GET", {"id": 1}, 302),
            ("donation_detail", "/payment-vault/donation/1", "GET", {"donation_id": 1}, 302),
            ("send_email", "/payment-vault/purchase/1/send-email", "POST", {"id": 1}, 403),
            (
                "send_donation_thank_you",
                "/payment-vault/donation/1/send-thank-you",
                "POST",
                {"donation_id": 1},
                403,
            ),
        ],
    )
    def test_locked_route_body_refuses(self, locked_route_app, endpoint_name, path, method, kwargs, expected):
        import routes.payment_vault as payment_vault_module

        app, _ = locked_route_app
        handler = getattr(payment_vault_module, endpoint_name)
        with app.test_request_context(path, method=method):
            response = handler(**kwargs)
        status = response[1] if isinstance(response, tuple) else response.status_code
        assert status == expected
        if status == 302:
            assert "unlock" in response.headers["Location"]


class TestPackageCrudExtra:
    def test_package_limits_flags_tier_parsing(self, app_factory):
        from models.package import TENANT_FLAG_COLUMNS, TENANT_LIMIT_COLUMNS
        from routes.payment_vault import _package_limits_flags_from_form

        app = app_factory()
        with app.app_context():
            invalid = _package_limits_flags_from_form(MultiDict({"tier_level": "not-an-int"}))
            assert invalid["tier_level"] == 10
            valid = _package_limits_flags_from_form(MultiDict({"tier_level": "7"}))
            assert valid["tier_level"] == 7
            current = MagicMock(tier_level=4)
            for column in TENANT_LIMIT_COLUMNS:
                setattr(current, column, 3)
            for column in TENANT_FLAG_COLUMNS:
                setattr(current, column, False)
            inherited = _package_limits_flags_from_form(MultiDict({}), current=current)
            assert inherited["tier_level"] == 4

    def test_create_package_success(self, unlocked_client, mocker):
        client, _ = unlocked_client
        mocker.patch("routes.payment_vault.VaultQueryService.find_package_by_slug", return_value=None)
        audit = mocker.patch("routes.payment_vault.LoggingCore.log_audit")

        resp = client.post(
            "/payment-vault/package/create",
            data={
                "name_ar": "باقة",
                "name_en": "Plan",
                "price": "49.5",
                "tier_level": "25",
                "sort_order": "2",
                "support_duration_months": "12",
            },
        )

        assert resp.status_code == 302
        audit.assert_called_once()
        assert audit.call_args.kwargs["action"] == "create"

    def test_edit_package_syncs_tenants_on_plan(self, unlocked_client, mocker):
        from models.package import TENANT_FLAG_COLUMNS, TENANT_LIMIT_COLUMNS

        client, _ = unlocked_client
        package = MagicMock()
        package.id = 2
        package.slug = "pro"
        package.name_ar = "باقة"
        package.name_en = "Plan"
        package.description_ar = ""
        package.description_en = ""
        package.price = Decimal("10")
        package.features = []
        package.badge_text = ""
        package.support_duration_months = 3
        package.tier_level = 10
        for column in TENANT_LIMIT_COLUMNS:
            setattr(package, column, 1)
        for column in TENANT_FLAG_COLUMNS:
            setattr(package, column, False)
        mocker.patch("routes.payment_vault.VaultQueryService.get_package_or_404", return_value=package)
        tenant = MagicMock(id=11)
        mocker.patch(
            "models.Tenant.query",
            MagicMock(filter_by=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[tenant])))),
        )
        sync = mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.sync_tenant_package_flags")

        resp = client.post("/payment-vault/package/2/edit", data={"name_ar": "باقة", "name_en": "Plan"})

        assert resp.status_code == 302
        sync.assert_called_once_with(11)

    def test_delete_package_success_and_failure(self, unlocked_client, mocker):
        client, _ = unlocked_client
        package = MagicMock()
        package.id = 2
        package.name_ar = "باقة"
        mocker.patch("routes.payment_vault.VaultQueryService.get_package_or_404", return_value=package)
        audit = mocker.patch("routes.payment_vault.LoggingCore.log_audit")
        mocker.patch("routes.payment_vault.db.session.delete")

        assert client.post("/payment-vault/package/2/delete").status_code == 200
        audit.assert_called_once()

        mocker.patch("routes.payment_vault.db.session.delete", side_effect=RuntimeError("db down"))
        failed = client.post("/payment-vault/package/2/delete")
        assert failed.status_code == 400
        assert failed.get_json()["success"] is False

    def test_reports_aggregates_monthly_rows(self, unlocked_client, mocker):
        client, _ = unlocked_client
        transaction = MagicMock(transaction_type="purchase", amount_usd=10)
        mocker.patch("routes.payment_vault.VaultQueryService.list_platform_records_desc", return_value=[transaction])
        now = datetime.now()
        monthly_row = MagicMock(y=now.year, m=now.month, transaction_type="purchase", total=10)
        mocker.patch(
            "routes.payment_vault.VaultQueryService.donation_monthly_aggregates",
            return_value=[monthly_row],
        )
        mocker.patch("routes.payment_vault.VaultQueryService.platform_package_purchase_counts", return_value={})

        with patch("routes.payment_vault.render_template", return_value="ok") as rendered:
            resp = client.get("/payment-vault/reports")

        assert resp.status_code == 200
        assert rendered.call_args.kwargs["monthly_purchases_data"][-1] == 10.0
        assert rendered.call_args.kwargs["summary"]["total_revenue"] == 10.0

    def test_legacy_lock_get_redirects_to_dashboard(self, unlocked_client):
        client, _ = unlocked_client
        resp = client.get("/payment-vault/lock")
        assert resp.status_code == 302
        assert "dashboard" in resp.headers["Location"]


class TestPurchaseActivationExpiry:
    def test_activation_without_tenant_row_skips_expiry(self, unlocked_client, mocker):
        client, _ = unlocked_client
        purchase = _purchase()
        mocker.patch("routes.payment_vault.VaultQueryService.get_purchase_or_404", return_value=purchase)
        mocker.patch("services.saas_provisioning_service.SaaSProvisioningService.activate_purchased_package")
        mocker.patch(
            "routes.payment_vault.VaultQueryService.find_purchase_donation_by_email",
            return_value=None,
        )
        mocker.patch("routes.payment_vault.db.session.get", return_value=None)

        resp = client.post("/payment-vault/purchase/9/activate")

        assert resp.status_code == 302
        assert purchase.expiry_date is None


@pytest.fixture
def trusted_api_client(app_factory, bypass_owner_auth):
    """Public-API client with a validated write key and fresh idempotency ledger."""
    from routes.payment_vault import payment_vault_bp

    app = app_factory(
        payment_vault_bp,
        config_overrides={"PAYMENT_VAULT_TRUSTED_ORIGINS": ["http://localhost:5000"]},
    )
    key = MagicMock(scope="write", service="payment_vault", tenant_id=1, created_by=9, id=7)
    package = MagicMock(is_active=True, price=Decimal("0"), slug="basic", name_ar="باقة")
    with (
        patch("routes.payment_vault.VaultQueryService.find_active_api_key", return_value=key),
        patch("routes.payment_vault.VaultQueryService.get_package_by_id", return_value=package),
        patch("routes.payment_vault.IdempotencyService.begin", return_value=(MagicMock(), None)),
        patch("routes.payment_vault.IdempotencyService.complete"),
        patch("routes.payment_vault.LoggingCore.log_audit"),
    ):
        yield app.test_client()


_API_HEADERS = {
    "Origin": "http://localhost:5000",
    "X-API-Key": "write-key",
    "Idempotency-Key": "envelope-error-1",
}


def _purchase_body(**overrides):
    body = {
        "package_id": 1,
        "customer_name": "Buyer",
        "customer_email": "buyer@example.com",
        "payment_method": "bank",
        "amount_paid": 100,
    }
    body.update(overrides)
    return body


class TestApiEnvelopeErrors:
    @pytest.mark.parametrize(
        "payment_details",
        ["not-a-dict", {"evil": 1}, {"note": {"nested": 1}}],
    )
    def test_purchase_payment_details_refused(self, trusted_api_client, payment_details):
        resp = trusted_api_client.post(
            "/payment-vault/api/purchase",
            json=_purchase_body(payment_details=payment_details),
            headers=_API_HEADERS,
        )
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    def test_purchase_invalid_duration_type(self, trusted_api_client):
        resp = trusted_api_client.post(
            "/payment-vault/api/purchase",
            json=_purchase_body(duration_type="bogus"),
            headers=_API_HEADERS,
        )
        assert resp.status_code == 400
        assert "duration_type" in resp.get_json()["message"]

    def test_purchase_invalid_package_id(self, trusted_api_client, mocker):
        mocker.patch("routes.payment_vault.parse_int_field", return_value=0)
        resp = trusted_api_client.post(
            "/payment-vault/api/purchase",
            json=_purchase_body(),
            headers=_API_HEADERS,
        )
        assert resp.status_code == 400
        assert "الباقة" in resp.get_json()["message"]

    def test_purchase_tenant_id_mismatch(self, trusted_api_client):
        resp = trusted_api_client.post(
            "/payment-vault/api/purchase",
            json=_purchase_body(tenant_id=2),
            headers=_API_HEADERS,
        )
        assert resp.status_code == 403
        assert "tenant_id" in resp.get_json()["message"]

    def test_purchase_without_key_tenant_is_refused(self, trusted_api_client, mocker):
        mocker.patch("routes.payment_vault._validate_api_key", return_value=None)
        mocker.patch("routes.payment_vault._check_idempotency_key", return_value=None)
        resp = trusted_api_client.post(
            "/payment-vault/api/purchase",
            json=_purchase_body(),
            headers=_API_HEADERS,
        )
        assert resp.status_code == 403
        assert "tenant" in resp.get_json()["message"]

    def test_purchase_matching_tenant_id_proceeds(self, trusted_api_client, mocker):
        gateway = MagicMock()
        gateway.create_payment.return_value = {"success": False, "error": "gateway down"}
        mocker.patch("routes.payment_vault.NOWPaymentsService", return_value=gateway)

        resp = trusted_api_client.post(
            "/payment-vault/api/purchase",
            json=_purchase_body(payment_method="crypto", tenant_id=1),
            headers=_API_HEADERS,
        )

        assert resp.status_code == 502
        gateway.create_payment.assert_called_once()
        assert gateway.create_payment.call_args.kwargs["tenant_id"] == 1

    def test_purchase_unexpected_failure_is_500(self, trusted_api_client, mocker):
        mocker.patch(
            "routes.payment_vault._validate_public_api_origin",
            side_effect=RuntimeError("origin service down"),
        )
        resp = trusted_api_client.post(
            "/payment-vault/api/purchase",
            json=_purchase_body(),
            headers=_API_HEADERS,
        )
        assert resp.status_code == 500

    @pytest.mark.parametrize("amount", ["not-a-number", None])
    def test_donation_invalid_amount(self, trusted_api_client, amount):
        resp = trusted_api_client.post(
            "/payment-vault/api/donation",
            json={"amount": amount, "payment_method": "crypto"},
            headers=_API_HEADERS,
        )
        assert resp.status_code == 400

    def test_donation_below_minimum(self, trusted_api_client):
        resp = trusted_api_client.post(
            "/payment-vault/api/donation",
            json={"amount": 5, "payment_method": "crypto"},
            headers=_API_HEADERS,
        )
        assert resp.status_code == 400

    def test_donation_without_valid_donation_row(self, trusted_api_client, mocker):
        gateway = MagicMock()
        gateway.create_payment.return_value = {
            "success": True,
            "payment_id": "np_donation",
            "pay_address": "addr_donation",
            "pay_amount": 1.0,
            "invoice_url": "https://nowpayments.io/invoice/donation",
        }
        mocker.patch("routes.payment_vault.NOWPaymentsService", return_value=gateway)
        mocker.patch(
            "routes.payment_vault.Donation.query",
            MagicMock(
                filter_by=MagicMock(
                    return_value=MagicMock(order_by=MagicMock(return_value=MagicMock(first=MagicMock())))
                )
            ),
        )

        resp = trusted_api_client.post(
            "/payment-vault/api/donation",
            json={"amount": 25, "payment_method": "crypto"},
            headers=_API_HEADERS,
        )

        assert resp.status_code == 201
        assert resp.get_json()["data"]["donation_id"] is None

    def test_donation_success_uses_integer_donation_id(self, trusted_api_client, mocker):
        gateway = MagicMock()
        gateway.create_payment.return_value = {
            "success": True,
            "payment_id": "np_donation_int",
            "pay_address": "addr_int",
            "pay_amount": 1.0,
            "invoice_url": "https://nowpayments.io/invoice/int",
        }
        mocker.patch("routes.payment_vault.NOWPaymentsService", return_value=gateway)
        mocker.patch(
            "routes.payment_vault.Donation.query",
            MagicMock(
                filter_by=MagicMock(
                    return_value=MagicMock(
                        order_by=MagicMock(return_value=MagicMock(first=MagicMock(return_value=MagicMock(id=7))))
                    )
                )
            ),
        )

        resp = trusted_api_client.post(
            "/payment-vault/api/donation",
            json={"amount": 25, "payment_method": "crypto"},
            headers=_API_HEADERS,
        )

        assert resp.status_code == 201
        assert resp.get_json()["data"]["donation_id"] == 7

    def test_donation_unexpected_failure_is_500(self, trusted_api_client, mocker):
        mocker.patch(
            "routes.payment_vault._validate_public_api_origin",
            side_effect=RuntimeError("origin service down"),
        )
        resp = trusted_api_client.post(
            "/payment-vault/api/donation",
            json={"amount": 25, "payment_method": "crypto"},
            headers=_API_HEADERS,
        )
        assert resp.status_code == 500


@pytest.fixture
def webhook_client(app_factory, bypass_owner_auth):
    from routes.payment_vault import payment_vault_bp

    app = app_factory(payment_vault_bp)
    vault = MagicMock()
    vault.id = 1
    vault.tenant_id = None
    vault.stripe_webhook_secret = "whsec_test"
    with (
        patch("routes.payment_vault._get_vault_for_current_tenant", return_value=vault),
        patch("routes.payment_vault.PaymentLog.log_action"),
        patch("services.integration_service.IntegrationService.webhook_secret_candidates", return_value=[]),
    ):
        yield app.test_client(), vault


class TestWebhookFailures:
    def test_stale_and_future_timestamps_rejected(self, app_factory):
        from routes.payment_vault import _reject_stale_webhook_timestamp

        app = app_factory()
        with app.app_context():
            old = datetime.now().astimezone().timestamp() - 3600
            response, status = _reject_stale_webhook_timestamp({"timestamp": old})
            assert status == 401
            future = datetime.now().astimezone().timestamp() + 3600
            _, status = _reject_stale_webhook_timestamp({"created_at": future})
            assert status == 401
            assert _reject_stale_webhook_timestamp({"payment_id": "p"}) is None

    def test_nowpayments_missing_secret_is_503(self, webhook_client, mocker):
        client, _ = webhook_client
        mocker.patch("utils.nowpayments_ipn.resolve_nowpayments_ipn_secret", return_value=None)
        resp = client.post("/payment-vault/webhook/nowpayments", json={"payment_id": "p"})
        assert resp.status_code == 503

    def test_nowpayments_bad_signature_is_403(self, webhook_client, mocker):
        client, _ = webhook_client
        mocker.patch("utils.nowpayments_ipn.resolve_nowpayments_ipn_secret", return_value="ipn_secret")
        mocker.patch("services.webhook_service.WebhookService.verify_nowpayments_signature", return_value=False)
        resp = client.post(
            "/payment-vault/webhook/nowpayments",
            json={"payment_id": "p", "payment_status": "finished"},
            headers={"x-nowpayments-sig": "bad"},
        )
        assert resp.status_code == 403
        assert "signature" in resp.get_json()["message"].lower()

    def test_nowpayments_duplicate_is_acknowledged(self, webhook_client, mocker):
        client, _ = webhook_client
        mocker.patch("utils.nowpayments_ipn.resolve_nowpayments_ipn_secret", return_value="ipn_secret")
        mocker.patch("services.webhook_service.WebhookService.verify_nowpayments_signature", return_value=True)
        mocker.patch("routes.payment_vault._is_duplicate_webhook", return_value=True)
        process = mocker.patch("services.webhook_service.WebhookService.process_nowpayments_webhook")

        resp = client.post(
            "/payment-vault/webhook/nowpayments",
            json={"payment_id": "p", "payment_status": "finished"},
            headers={"x-nowpayments-sig": "valid"},
        )

        assert resp.status_code == 200
        assert resp.get_json()["data"]["status"] == "duplicate"
        process.assert_not_called()

    def test_nowpayments_dedup_outage_is_503(self, webhook_client, mocker):
        from routes.payment_vault import WebhookDedupUnavailable

        client, _ = webhook_client
        mocker.patch("utils.nowpayments_ipn.resolve_nowpayments_ipn_secret", return_value="ipn_secret")
        mocker.patch("services.webhook_service.WebhookService.verify_nowpayments_signature", return_value=True)
        mocker.patch("routes.payment_vault._is_duplicate_webhook", side_effect=WebhookDedupUnavailable("down"))

        resp = client.post(
            "/payment-vault/webhook/nowpayments",
            json={"payment_id": "p", "payment_status": "finished"},
            headers={"x-nowpayments-sig": "valid"},
        )

        assert resp.status_code == 503
        assert "deduplication" in resp.get_json()["message"]

    def test_nowpayments_marker_failure_does_not_fail_webhook(self, webhook_client, mocker):
        client, _ = webhook_client
        mocker.patch("utils.nowpayments_ipn.resolve_nowpayments_ipn_secret", return_value="ipn_secret")
        mocker.patch("services.webhook_service.WebhookService.verify_nowpayments_signature", return_value=True)
        mocker.patch("routes.payment_vault._is_duplicate_webhook", return_value=False)
        mocker.patch(
            "services.webhook_service.WebhookService.process_nowpayments_webhook",
            return_value={"success": True},
        )
        mocker.patch("routes.payment_vault._mark_webhook_processed", side_effect=RuntimeError("cache down"))

        resp = client.post(
            "/payment-vault/webhook/nowpayments",
            json={"payment_id": "p", "payment_status": "finished"},
            headers={"x-nowpayments-sig": "valid"},
        )

        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    def test_stripe_missing_secret_is_503(self, webhook_client):
        client, vault = webhook_client
        vault.stripe_webhook_secret = ""
        resp = client.post("/payment-vault/webhook/stripe", json={"id": "evt_1", "type": "x"})
        assert resp.status_code == 503

    def test_stripe_bad_signature_is_403(self, webhook_client, mocker):
        client, _ = webhook_client
        mocker.patch("services.webhook_service.WebhookService.verify_stripe_signature", return_value=False)
        resp = client.post(
            "/payment-vault/webhook/stripe",
            json={"id": "evt_1", "type": "x"},
            headers={"Stripe-Signature": "bad"},
        )
        assert resp.status_code == 403

    def test_stripe_dedup_outage_is_503(self, webhook_client, mocker):
        from routes.payment_vault import WebhookDedupUnavailable

        client, _ = webhook_client
        mocker.patch("services.webhook_service.WebhookService.verify_stripe_signature", return_value=True)
        mocker.patch("routes.payment_vault._is_duplicate_webhook", side_effect=WebhookDedupUnavailable("down"))
        resp = client.post(
            "/payment-vault/webhook/stripe",
            json={"id": "evt_1", "type": "x"},
            headers={"Stripe-Signature": "valid"},
        )
        assert resp.status_code == 503

    def test_stripe_marker_failure_does_not_fail_webhook(self, webhook_client, mocker):
        client, _ = webhook_client
        mocker.patch("services.webhook_service.WebhookService.verify_stripe_signature", return_value=True)
        mocker.patch("routes.payment_vault._is_duplicate_webhook", return_value=False)
        mocker.patch(
            "services.webhook_service.WebhookService.process_stripe_webhook",
            return_value={"success": True},
        )
        mocker.patch("routes.payment_vault._mark_webhook_processed", side_effect=RuntimeError("cache down"))

        resp = client.post(
            "/payment-vault/webhook/stripe",
            json={"id": "evt_1", "type": "x"},
            headers={"Stripe-Signature": "valid"},
        )

        assert resp.status_code == 200
        assert resp.get_json()["success"] is True


class TestPlatformFeesExtra:
    def test_json_failure_returns_400(self, unlocked_client, mocker):
        client, _ = unlocked_client
        mocker.patch(
            "services.azad_platform_fee_service.AzadPlatformFeeService.confirm_settlement_paid",
            side_effect=RuntimeError("fee service down"),
        )
        resp = client.post(
            "/payment-vault/platform-fees/confirm",
            json={"fee_ids": [1]},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    def test_form_failure_redirects_to_dashboard(self, unlocked_client, mocker):
        client, _ = unlocked_client
        mocker.patch(
            "services.azad_platform_fee_service.AzadPlatformFeeService.confirm_settlement_paid",
            side_effect=RuntimeError("fee service down"),
        )
        resp = client.post("/payment-vault/platform-fees/confirm", data={"fee_ids": ["1"]})
        assert resp.status_code == 302
        assert "dashboard" in resp.headers["Location"]

    def test_auto_approve_reports_skipped_unverified(self, unlocked_client, mocker):
        client, _ = unlocked_client
        mocker.patch(
            "services.auto_approval_service.AutoApprovalService.run_auto_approval",
            return_value={"skipped_unverified": 2, "total_approved": 0},
        )
        resp = client.post("/payment-vault/auto-approve")
        assert resp.status_code == 302
        assert any("تخطي" in message for message in _flashes(client))
