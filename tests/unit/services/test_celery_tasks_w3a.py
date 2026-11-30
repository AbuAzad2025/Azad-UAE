"""Wave 3A: worker app context, carrier tenant scoping and commit boundaries.

These tests mock ``app.create_app`` at the worker boundary: a real Celery task
boots its own app, which must not happen inside the test process. The mocked
app exposes a recorder context manager so every test can prove the task body
actually ran under ``app.app_context()``.
"""

from __future__ import annotations

import contextlib
import inspect
from unittest.mock import MagicMock, call

import pytest


@pytest.fixture
def worker_app(mocker):
    """Stand-in for the app a Celery task builds, with a recordable context."""
    app = MagicMock()
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=None)
    ctx.__exit__ = MagicMock(return_value=False)
    app.app_context.return_value = ctx
    create_app = mocker.patch("app.create_app", return_value=app)
    return app, ctx, create_app


@pytest.fixture
def txn_recorder(mocker):
    """Replace the worker's commit boundary with a recorder (no real commit).

    The tasks import ``atomic_transaction`` directly, so it is patched where it
    is used. A recording context manager lets a test prove the boundary was
    entered exactly once for the run without committing on the test session.
    """
    entered: list[str] = []

    @contextlib.contextmanager
    def recorder(description):
        entered.append(description)
        yield

    mocker.patch("services.celery_tasks.atomic_transaction", recorder)
    return entered


def _shipments(mocker, tenants, all_result=None, side_effect=None):
    """Mock the tenant query and the per-tenant shipment query."""
    mock_db = mocker.patch("extensions.db")
    mock_db.session.query.return_value.filter.return_value.distinct.return_value.all.return_value = tenants

    from models.shipment import Shipment

    shipment_query = MagicMock()
    if side_effect is not None:
        shipment_query.filter.return_value.all.side_effect = side_effect
    else:
        shipment_query.filter.return_value.all.return_value = all_result or []
    mocker.patch.object(Shipment, "query", shipment_query)
    return shipment_query


class TestWorkerAppContext:
    """DB-touching tasks must push an app context before using db/current_app."""

    def test_sync_carrier_tracking_pushes_app_context(self, mocker, worker_app, txn_recorder):
        app, ctx, create_app = worker_app
        _shipments(mocker, [], [])
        log = mocker.patch("services.celery_tasks.logger")

        from services.celery_tasks import sync_carrier_tracking

        assert sync_carrier_tracking() == {"synced": 0, "total": 0, "failed": 0}
        create_app.assert_called_once_with()
        app.app_context.assert_called_once_with()
        ctx.__enter__.assert_called_once_with()
        ctx.__exit__.assert_called_once()
        # The worker owns one real commit boundary even for an empty run.
        assert txn_recorder == ["sync_carrier_tracking"]
        log.warning.assert_not_called()

    def test_send_abandoned_cart_reminders_pushes_app_context(self, mocker, worker_app, txn_recorder):
        app, ctx, create_app = worker_app
        mock_db = mocker.patch("extensions.db")
        mock_db.session.query.return_value.filter.return_value.distinct.return_value.all.return_value = []

        from models.shop_abandoned_cart import ShopAbandonedCart

        cart_query = MagicMock()
        cart_query.filter.return_value.all.return_value = []
        mocker.patch.object(ShopAbandonedCart, "query", cart_query)

        from services.celery_tasks import send_abandoned_cart_reminders

        assert send_abandoned_cart_reminders() == {"sent": 0, "skipped": 0, "failed": 0}
        create_app.assert_called_once_with()
        app.app_context.assert_called_once_with()
        ctx.__enter__.assert_called_once_with()
        ctx.__exit__.assert_called_once()

    def test_revaluate_open_fx_items_pushes_app_context(self, mocker, worker_app, txn_recorder):
        app, ctx, create_app = worker_app
        summary = {"ar_count": 0, "ap_count": 0, "entry_ids": []}
        mocker.patch(
            "services.fx_revaluation_service.revaluate_open_items",
            return_value=summary,
        )

        from services.celery_tasks import revaluate_open_fx_items

        assert revaluate_open_fx_items(9) is summary
        create_app.assert_called_once_with()
        app.app_context.assert_called_once_with()
        ctx.__enter__.assert_called_once_with()
        ctx.__exit__.assert_called_once()
        assert txn_recorder == ["revaluate_open_fx_items"]


class TestCarrierTenantScoping:
    """The carrier query is issued once per tenant with an explicit predicate."""

    def test_query_is_iterated_per_tenant(self, mocker, worker_app, txn_recorder):
        sh1 = MagicMock(tenant_id=1, id=1)
        sh2 = MagicMock(tenant_id=2, id=2)
        shipment_query = _shipments(mocker, [(1,), (2,)], side_effect=[[sh1], [sh2]])

        sync = mocker.patch(
            "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
            return_value={"success": True},
        )

        from services.celery_tasks import sync_carrier_tracking

        assert sync_carrier_tracking() == {"synced": 2, "total": 2, "failed": 0}
        assert shipment_query.filter.call_count == 2
        for tenant_id, one_call in zip((1, 2), shipment_query.filter.call_args_list, strict=True):
            # Every per-tenant query carries an explicit tenant predicate; no
            # request-scoped g.active_tenant_id is involved. SQLAlchemy renders
            # the bound value as a parameter, so inspect the expression tree.
            tenant_predicates = [
                arg
                for arg in one_call.args
                if getattr(getattr(arg, "left", None), "key", None) == "tenant_id"
                and getattr(getattr(arg, "right", None), "value", None) == tenant_id
            ]
            assert len(tenant_predicates) == 1
        assert [c.args[0] for c in sync.call_args_list] == [sh1, sh2]
        assert [c.kwargs["tenant_id"] for c in sync.call_args_list] == [1, 2]

    def test_query_failure_is_logged_and_counted(self, mocker, worker_app):
        _shipments(mocker, [(1,)], side_effect=RuntimeError("db down"))
        log = mocker.patch("services.celery_tasks.logger")

        from services.celery_tasks import sync_carrier_tracking

        result = sync_carrier_tracking()
        assert result["synced"] == 0
        assert result["failed"] == 1
        assert result["reason"] == "query failed"
        assert "db down" in result["error"]
        log.warning.assert_called_once()
        assert log.warning.call_args.kwargs["exc_info"] is True
        assert any("db down" in str(arg) for arg in log.warning.call_args.args)

    def test_per_shipment_failure_is_logged_and_counted(self, mocker, worker_app, txn_recorder):
        shipment = MagicMock(tenant_id=4, id=44)
        _shipments(mocker, [(4,)], side_effect=[[shipment]])
        mocker.patch(
            "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
            side_effect=RuntimeError("carrier down"),
        )
        log = mocker.patch("services.celery_tasks.logger")

        from services.celery_tasks import sync_carrier_tracking

        assert sync_carrier_tracking() == {"synced": 0, "total": 1, "failed": 1}
        log.warning.assert_called_once()
        assert log.warning.call_args.kwargs["exc_info"] is True
        assert any("carrier down" in str(arg) for arg in log.warning.call_args.args)

    def test_no_noop_atomic_boundary(self, mocker, worker_app):
        """The boundary is real: sync work runs inside it and commit happens once."""
        from services.celery_tasks import sync_carrier_tracking

        source = inspect.getsource(sync_carrier_tracking)
        assert "atomic_transaction" in source
        assert "pass" not in source
        assert "app_context" in source

        commit = mocker.patch("extensions.db.session.commit")
        mocker.patch("extensions.db.session.rollback")
        mocker.patch(
            "extensions.db.session.query"
        ).return_value.filter.return_value.distinct.return_value.all.return_value = [(1,)]

        shipment = MagicMock(tenant_id=1, id=1)
        from models.shipment import Shipment

        shipment_query = MagicMock()
        shipment_query.filter.return_value.all.return_value = [shipment]
        mocker.patch.object(Shipment, "query", shipment_query)
        sync = mocker.patch(
            "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
            return_value={"success": True},
        )

        assert sync_carrier_tracking() == {"synced": 1, "total": 1, "failed": 0}
        sync.assert_called_once_with(shipment, tenant_id=1)
        commit.assert_called_once_with()


class TestFxCommitBoundary:
    """The flush-only FX service is committed exactly once by the worker."""

    def test_wraps_call_in_named_atomic_transaction(self, mocker, worker_app):
        entered: list[str] = []

        @contextlib.contextmanager
        def recorder(description):
            entered.append(description)
            yield

        mocker.patch("services.celery_tasks.atomic_transaction", recorder)
        summary = {"ar_count": 0, "ap_count": 0, "entry_ids": []}
        revalue = mocker.patch(
            "services.fx_revaluation_service.revaluate_open_items",
            return_value=summary,
        )

        from services.celery_tasks import revaluate_open_fx_items

        assert revaluate_open_fx_items(9) is summary
        assert entered == ["revaluate_open_fx_items"]
        revalue.assert_called_once_with(tenant_id=9)

    def test_commits_once(self, mocker, worker_app):
        mocker.patch(
            "services.fx_revaluation_service.revaluate_open_items",
            return_value={"ar_count": 0, "ap_count": 0},
        )
        commit = mocker.patch("extensions.db.session.commit")

        from services.celery_tasks import revaluate_open_fx_items

        assert revaluate_open_fx_items(3) == {"ar_count": 0, "ap_count": 0}
        commit.assert_called_once_with()


def test_carrier_task_passes_shipment_tenant_id(mocker, worker_app, txn_recorder):
    """The tenant stamp on the sync call comes from the shipment itself."""
    shipment = MagicMock(tenant_id=4, id=4)
    _shipments(mocker, [(4,)], all_result=[shipment])
    sync = mocker.patch(
        "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
        return_value={"success": False},
    )

    from services.celery_tasks import sync_carrier_tracking

    assert sync_carrier_tracking() == {"synced": 0, "total": 1, "failed": 1}
    assert sync.call_args_list == [call(shipment, tenant_id=4)]
