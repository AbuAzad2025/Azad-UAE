"""Cov4: celery_tasks — schedule parse/no-op tasks/cache/abandoned-cart arcs.

Skipped-with-reason (need live infra / unsafe in test env): every task that
bootstraps a default-config app via ``create_app()`` —
run_inventory_reconciliation, send_invoice_email, auto_backup_database,
update_exchange_rates, train_neural_models, send_payment_reminders.
A bare ``create_app()`` uses development config (dev database + real
network/mail gateways), so executing them here would touch the dev DB and
external providers. They are not testable in isolation.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from services.celery_tasks import (
    _parse_backup_schedule,
    cleanup_old_cache,
    generate_monthly_report,
    send_abandoned_cart_reminders,
)


@pytest.fixture(autouse=True)
def _task_app_is_stubbed():
    """Worker tasks call ``create_app()``; keep them inside the test context.

    A stubbed context manager satisfies ``with app.app_context():`` without
    pushing a second Flask app context. A real nested context would rebind
    Flask-SQLAlchemy's scoped session, so writes made by the task would land
    on a different session than the one the ``db_session`` fixture asserts on.
    """
    app = MagicMock()
    app.app_context.return_value = MagicMock()
    # Keep the task's commit boundary from committing the db_session fixture's
    # savepoint — a real commit would leak carts into the next test.
    with (
        patch("app.create_app", return_value=app),
        patch(
            "services.celery_tasks.atomic_transaction",
            side_effect=lambda _name: contextlib.nullcontext(),
        ),
    ):
        yield


def test_parse_backup_schedule_branches():
    assert str(_parse_backup_schedule(None)) == str(_parse_backup_schedule(""))
    assert str(_parse_backup_schedule("bogus")) == str(_parse_backup_schedule("0 2 * * *"))
    parsed = _parse_backup_schedule("15 3 * * 1")
    assert parsed.minute == {15}
    assert parsed.hour == {3}
    assert parsed.day_of_week == {1}


def test_generate_monthly_report_noop():
    out = generate_monthly_report(1, 2026)
    assert out["success"] is False
    assert "ReportService" in out["error"]


def test_cleanup_old_cache_success_and_failure():
    assert cleanup_old_cache() == {"success": True, "message": "Cache cleared"}
    with patch("extensions.cache.clear", side_effect=RuntimeError("redis down")):
        out = cleanup_old_cache()
        assert out == {"success": False, "error": "redis down"}


def test_abandoned_cart_no_carts_is_noop(db_session):
    assert send_abandoned_cart_reminders() == {"sent": 0, "skipped": 0, "failed": 0}


def test_abandoned_cart_first_reminder_skips_storeless(db_session, sample_tenant):
    from models.shop_abandoned_cart import ShopAbandonedCart

    cart = ShopAbandonedCart(
        tenant_id=sample_tenant.id,
        created_at=datetime.now(UTC) - timedelta(hours=2),
        reminder_sent_at=None,
        recovered=False,
        reminder_count=0,
    )
    db_session.add(cart)
    db_session.flush()
    # No store for the tenant: a clean skip, counted but not a failed reminder.
    with patch("services.store_service.StoreService.get_tenant_store", return_value=None):
        assert send_abandoned_cart_reminders() == {"sent": 0, "skipped": 1, "failed": 0}
    db_session.refresh(cart)
    assert cart.reminder_sent_at is None
    assert cart.reminder_count == 0


def test_abandoned_cart_second_reminder_updates_count(db_session, sample_tenant):
    from models.shop_abandoned_cart import ShopAbandonedCart

    cart = ShopAbandonedCart(
        tenant_id=sample_tenant.id,
        created_at=datetime.now(UTC) - timedelta(hours=30),
        reminder_sent_at=datetime.now(UTC) - timedelta(hours=26),
        recovered=False,
        reminder_count=1,
    )
    db_session.add(cart)
    db_session.flush()
    store = SimpleNamespace(email="store@example.com")
    with patch("services.store_service.StoreService.get_tenant_store", return_value=store):
        assert send_abandoned_cart_reminders() == {"sent": 1, "skipped": 0, "failed": 0}
    db_session.refresh(cart)
    assert cart.reminder_count == 2


def test_abandoned_cart_missing_email_skips_cleanly(mocker):
    """A store with no email skips without mutating the cart or counting a failure."""
    from models.shop_abandoned_cart import ShopAbandonedCart

    cart = MagicMock(id=5, tenant_id=1, reminder_count=0, reminder_sent_at=None)
    mock_db = mocker.patch("extensions.db")
    mock_db.session.query.return_value.filter.return_value.distinct.return_value.all.side_effect = [[(1,)], []]
    cart_query = MagicMock()
    cart_query.filter.return_value.all.return_value = [cart]
    mocker.patch.object(ShopAbandonedCart, "query", cart_query)
    mocker.patch(
        "services.store_service.StoreService.get_tenant_store",
        return_value=SimpleNamespace(email=""),
    )
    log = mocker.patch("services.celery_tasks.logger")

    assert send_abandoned_cart_reminders() == {"sent": 0, "skipped": 1, "failed": 0}
    assert cart.reminder_sent_at is None
    log.warning.assert_not_called()


def test_abandoned_cart_flush_failure_is_logged_and_counted(mocker):
    """A DB/flush failure is WARNING-logged with detail and counted, never a success."""
    from models.shop_abandoned_cart import ShopAbandonedCart

    cart = MagicMock(id=6, tenant_id=1, reminder_count=0, reminder_sent_at=None)
    mock_db = mocker.patch("extensions.db")
    mock_db.session.query.return_value.filter.return_value.distinct.return_value.all.side_effect = [[(1,)], []]
    cart_query = MagicMock()
    cart_query.filter.return_value.all.return_value = [cart]
    mocker.patch.object(ShopAbandonedCart, "query", cart_query)
    mocker.patch(
        "services.store_service.StoreService.get_tenant_store",
        return_value=SimpleNamespace(email="store@example.com"),
    )
    mock_db.session.flush.side_effect = RuntimeError("flush boom")
    log = mocker.patch("services.celery_tasks.logger")

    assert send_abandoned_cart_reminders() == {"sent": 0, "skipped": 0, "failed": 1}
    log.warning.assert_called_once()
    assert log.warning.call_args.kwargs["exc_info"] is True
    assert any("flush boom" in str(arg) for arg in log.warning.call_args.args)
