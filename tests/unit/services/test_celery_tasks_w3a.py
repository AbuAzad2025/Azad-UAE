"""Wave 3A: worker app context, carrier tenant scoping and FX commit boundary.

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


class TestWorkerAppContext:
    """Both repaired tasks must push an app context before touching db/current_app."""

    def test_sync_carrier_tracking_pushes_app_context(self, mocker, worker_app):
        app, ctx, create_app = worker_app
        mock_db = mocker.patch("extensions.db")
        mock_db.session.query.return_value.filter.return_value.distinct.return_value.all.return_value = []

        from models.shipment import Shipment

        shipment_query = MagicMock()
        shipment_query.filter.return_value.all.return_value = []
        mocker.patch.object(Shipment, "query", shipment_query)

        from services.celery_tasks import sync_carrier_tracking

        assert sync_carrier_tracking() == {"synced": 0, "total": 0}
        create_app.assert_called_once_with()
        app.app_context.assert_called_once_with()
        ctx.__enter__.assert_called_once_with()
        ctx.__exit__.assert_called_once()

    def test_send_abandoned_cart_reminders_pushes_app_context(self, mocker, worker_app):
        app, ctx, create_app = worker_app
        mock_db = mocker.patch("extensions.db")
        mock_db.session.query.return_value.filter.return_value.distinct.return_value.all.return_value = []

        from models.shop_abandoned_cart import ShopAbandonedCart

        cart_query = MagicMock()
        cart_query.filter.return_value.all.return_value = []
        mocker.patch.object(ShopAbandonedCart, "query", cart_query)

        from services.celery_tasks import send_abandoned_cart_reminders

        assert send_abandoned_cart_reminders() is None
        create_app.assert_called_once_with()
        app.app_context.assert_called_once_with()
        ctx.__enter__.assert_called_once_with()
        ctx.__exit__.assert_called_once()


class TestCarrierTenantScoping:
    """The carrier query is issued once per tenant with an explicit predicate."""

    def test_query_is_iterated_per_tenant(self, mocker, worker_app):
        _app, _ctx, _create_app = worker_app
        mock_db = mocker.patch("extensions.db")
        mock_db.session.query.return_value.filter.return_value.distinct.return_value.all.return_value = [
            (1,),
            (2,),
        ]

        from models.shipment import Shipment

        shipment_query = MagicMock()
        sh1 = MagicMock(tenant_id=1)
        sh2 = MagicMock(tenant_id=2)
        shipment_query.filter.return_value.all.side_effect = [[sh1], [sh2]]
        mocker.patch.object(Shipment, "query", shipment_query)

        sync = mocker.patch(
            "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
            return_value={"success": True},
        )

        from services.celery_tasks import sync_carrier_tracking

        assert sync_carrier_tracking() == {"synced": 2, "total": 2}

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

    def test_query_failure_is_reported(self, mocker, worker_app):
        _app, _ctx, _create_app = worker_app
        mock_db = mocker.patch("extensions.db")
        mock_db.session.query.return_value.filter.return_value.distinct.return_value.all.return_value = [(1,)]

        from models.shipment import Shipment

        shipment_query = MagicMock()
        shipment_query.filter.return_value.all.side_effect = RuntimeError("db down")
        mocker.patch.object(Shipment, "query", shipment_query)

        from services.celery_tasks import sync_carrier_tracking

        assert sync_carrier_tracking() == {"synced": 0, "error": "query failed"}

    def test_no_noop_atomic_boundary(self):
        from services.celery_tasks import sync_carrier_tracking

        source = inspect.getsource(sync_carrier_tracking)
        # The removed `with atomic_transaction(...): pass` was a no-op commit
        # boundary that hid the fact that the sync loop was write-free.
        assert "atomic_transaction" not in source
        assert "pass" not in source
        assert "app_context" in source


class TestFxCommitBoundary:
    """The flush-only FX service is committed exactly once by the worker."""

    def test_wraps_call_in_named_atomic_transaction(self, mocker, worker_app):
        _app, _ctx, _create_app = worker_app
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
        _app, _ctx, _create_app = worker_app
        mocker.patch(
            "services.fx_revaluation_service.revaluate_open_items",
            return_value={"ar_count": 0, "ap_count": 0},
        )
        commit = mocker.patch("extensions.db.session.commit")

        from services.celery_tasks import revaluate_open_fx_items

        assert revaluate_open_fx_items(3) == {"ar_count": 0, "ap_count": 0}
        commit.assert_called_once_with()


def test_carrier_task_passes_shipment_tenant_id(mocker, worker_app):
    """The tenant stamp on the sync call comes from the shipment itself."""
    _app, _ctx, _create_app = worker_app
    mock_db = mocker.patch("extensions.db")
    mock_db.session.query.return_value.filter.return_value.distinct.return_value.all.return_value = [(4,)]

    from models.shipment import Shipment

    shipment_query = MagicMock()
    shipment = MagicMock(tenant_id=4)
    shipment_query.filter.return_value.all.return_value = [shipment]
    mocker.patch.object(Shipment, "query", shipment_query)
    sync = mocker.patch(
        "services.carrier_tracking_service.CarrierTrackingService.sync_shipment",
        return_value={"success": False},
    )

    from services.celery_tasks import sync_carrier_tracking

    assert sync_carrier_tracking() == {"synced": 0, "total": 1}
    assert sync.call_args_list == [call(shipment, tenant_id=4)]
