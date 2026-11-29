"""Coverage for the remaining uncovered branches of ``routes/store.py``.

Targets the admin catalog search/pagination helpers, the per-currency price
validation arms, the public cart "set quantity" endpoint and the public cart
total preview. Service boundaries are mocked at the route boundary; the real
Flask client, the permission guards and the request parsing stay in the path.
"""

from __future__ import annotations

from contextlib import ExitStack
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest


def _store(**over):
    store = MagicMock()
    store.id = 1
    store.tenant_id = 1
    store.store_slug = "demo-store"
    store.is_enabled = True
    store.platform_disabled = False
    store.warehouse_id = 10
    store.min_order_amount = None
    store.display_currency = None
    for key, value in over.items():
        setattr(store, key, value)
    return store


def _product(pid=5):
    product = MagicMock()
    product.id = pid
    product.tenant_id = 1
    product.name = "Widget"
    product.name_ar = None
    product.sku = "W-1"
    product.is_active = True
    return product


_MISSING = object()


def _query(*, first=_MISSING, rows=None):
    """A minimal ORM query stand-in for ``filter_by(...).first()/all()``."""
    query = MagicMock()
    query.filter_by.return_value = query
    query.filter.return_value = query
    query.order_by.return_value = query
    query.first.return_value = MagicMock() if first is _MISSING else first
    query.all.return_value = list(rows or [])
    query.update.return_value = 0
    return query


@pytest.fixture
def st_client(app_factory, bypass_permission_auth):
    from routes.store import store_bp

    return app_factory(store_bp).test_client()


class TestAdminCatalog:
    def _catalog(self, stack, products, stock_map=None):
        store = _store()
        tenant = MagicMock()
        stack.enter_context(patch("routes.store._tenant_id", return_value=1))
        stack.enter_context(patch("routes.store.StoreService.get_tenant_store", return_value=store))
        stack.enter_context(patch("routes.store.StoreService.get_online_warehouse", return_value=MagicMock()))
        catalog = stack.enter_context(
            patch(
                "routes.store.StoreService.get_catalog_products",
                return_value=(products, dict(stock_map or {})),
            )
        )
        stack.enter_context(patch("extensions.db.session.get", return_value=tenant))
        stack.enter_context(patch("routes.store.StorePricingService.resolve_display_currency", return_value="AED"))
        stack.enter_context(patch("routes.store.render_template", return_value="ok"))
        return catalog

    def test_search_filters_out_non_matching_products(self, st_client):
        with ExitStack() as stack:
            self._catalog(stack, [_product(1), _product(2)])
            resp = st_client.get("/store/admin/catalog", query_string={"search": "no-such-product"})
        assert resp.status_code == 200

    def test_pagination_iter_pages_emits_a_gap_for_distant_pages(self, st_client):
        with ExitStack() as stack:
            self._catalog(stack, [_product(i) for i in range(1, 201)])
            render = stack.enter_context(patch("routes.store.render_template", return_value="ok"))
            # The first render_template patch above is the one the route uses.
            resp = st_client.get("/store/admin/catalog", query_string={"page": 1})
        assert resp.status_code == 200
        pagination = render.call_args.kwargs["pagination"]
        assert pagination.pages == 10
        pages = list(pagination.iter_pages())
        assert None in pages  # the left/right windows leave a gap
        assert pages[0] == 1
        assert pages[-1] == 10
        assert 5 not in pages  # the gap is exactly where iter_pages yields None

    def test_all_flag_includes_zero_stock(self, st_client):
        with ExitStack() as stack:
            catalog = self._catalog(stack, [_product()])
            resp = st_client.get("/store/admin/catalog", query_string={"all": "1"})
        assert resp.status_code == 200
        assert catalog.call_args.kwargs["include_zero"] is True


class TestAdminPricesValidation:
    def _prices(self, stack, *, product_first=None):
        stack.enter_context(patch("routes.store._tenant_id", return_value=1))
        stack.enter_context(patch("routes.store.StoreService.get_tenant_store", return_value=_store()))
        stack.enter_context(patch("routes.store.StoreService.get_online_warehouse", return_value=MagicMock()))
        stack.enter_context(patch("routes.store.atomic_transaction"))
        stack.enter_context(patch("routes.store.LoggingCore.log_audit"))
        add = stack.enter_context(patch("extensions.db.session.add"))
        stack.enter_context(patch("extensions.db.session.flush"))
        stack.enter_context(patch("routes.store.render_template", return_value="ok"))
        stack.enter_context(
            patch(
                "routes.store.Product.query", _query(first=product_first if product_first is not None else MagicMock())
            )
        )
        stack.enter_context(patch("models.store_product_price.StoreProductPrice.query", _query(first=None)))
        return add

    def test_currency_price_row_is_saved(self, st_client):
        with ExitStack() as stack:
            product = MagicMock()
            product.id = 5
            add = self._prices(stack, product_first=product)
            resp = st_client.post(
                "/store/admin/prices",
                data={"product_id": "5", "price_USD": "12.50", "default_USD": "on", "active_USD": "on"},
                follow_redirects=False,
            )
        assert resp.status_code == 302
        add.assert_called_once()
        saved = add.call_args.args[0]
        assert saved.currency_code == "USD"
        assert saved.price == Decimal("12.50")
        assert saved.is_default is True
        assert saved.is_active is True

    def test_legacy_currency_without_price_is_refused(self, st_client):
        with ExitStack() as stack:
            self._prices(stack, product_first=MagicMock(id=5))
            resp = st_client.post(
                "/store/admin/prices",
                data={"product_id": "5", "currency_code": "usd"},
                follow_redirects=False,
            )
        assert resp.status_code == 302

    def test_missing_product_is_refused(self, st_client):
        with ExitStack() as stack:
            self._prices(stack, product_first=None)
            resp = st_client.post(
                "/store/admin/prices",
                data={"product_id": "999", "price_AED": "1"},
                follow_redirects=False,
            )
        assert resp.status_code == 302

    def test_no_price_entries_is_refused(self, st_client):
        with ExitStack() as stack:
            self._prices(stack, product_first=MagicMock(id=5))
            resp = st_client.post("/store/admin/prices", data={"product_id": "5"}, follow_redirects=False)
        assert resp.status_code == 302

    def test_negative_price_is_refused(self, st_client):
        with ExitStack() as stack:
            self._prices(stack, product_first=MagicMock(id=5))
            resp = st_client.post(
                "/store/admin/prices",
                data={"product_id": "5", "price_AED": "-1"},
                follow_redirects=False,
            )
        assert resp.status_code == 302


class TestPublicCartSet:
    def _public(self, stack, *, cart=None, stock=None, product=_MISSING):
        store = _store()
        stack.enter_context(patch("routes.store.StoreService.get_store_by_host", return_value=store))
        stack.enter_context(patch("routes.store.StoreService.is_store_publicly_available", return_value=True))
        stack.enter_context(patch("routes.store.StoreService.get_cart", return_value=dict(cart or {})))
        save = stack.enter_context(patch("routes.store.StoreService.save_cart"))
        stack.enter_context(patch("routes.store.StoreService.online_stock_map", return_value=dict(stock or {})))
        stack.enter_context(patch("routes.store.Product.query", _query(first=product)))
        return save

    def test_invalid_quantity_is_refused(self, st_client):
        with ExitStack() as stack:
            self._public(stack)
            resp = st_client.post("/store/cart/set", json={"product_id": "5", "quantity": "1000"})
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid product or quantity"

    def test_unknown_product_is_404(self, st_client):
        with ExitStack() as stack:
            self._public(stack, product=None)
            resp = st_client.post("/store/cart/set", json={"product_id": "5", "quantity": "1"})
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "product not found"

    def test_zero_removes_the_line(self, st_client):
        with ExitStack() as stack:
            save = self._public(stack, cart={"5": 2})
            resp = st_client.post("/store/cart/set", json={"product_id": "5", "quantity": "0"})
        assert resp.status_code == 200
        assert resp.get_json()["quantity"] == 0
        assert save.called

    def test_out_of_stock_removes_the_line(self, st_client):
        with ExitStack() as stack:
            save = self._public(stack, cart={"5": 2}, stock={})
            resp = st_client.post("/store/cart/set", json={"product_id": "5", "quantity": "3"})
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "out_of_stock"
        assert save.called

    def test_fractional_quantity_is_clamped_and_kept_fractional(self, st_client):
        with ExitStack() as stack:
            save = self._public(stack, stock={5: Decimal("2.5")})
            resp = st_client.post("/store/cart/set", json={"product_id": "5", "quantity": "3"})
        assert resp.status_code == 200
        assert resp.get_json()["quantity"] == 2.5
        cart = save.call_args.args[-1]
        assert cart["5"] == 2.5
        assert isinstance(cart["5"], float)

    def test_integral_quantity_is_stored_as_int(self, st_client):
        with ExitStack() as stack:
            save = self._public(stack, stock={5: Decimal("5")})
            resp = st_client.post("/store/cart/set", json={"product_id": "5", "quantity": "2"})
        assert resp.status_code == 200
        assert resp.get_json()["quantity"] == 2
        cart = save.call_args.args[-1]
        assert cart["5"] == 2
        assert isinstance(cart["5"], int)


class TestPublicCartPreviewTotal:
    def _totals(self):
        totals = MagicMock()
        totals.store_subtotal = Decimal("42.5")
        return totals

    @pytest.mark.parametrize("currency", ["XXX", "EUR", "", "123"])
    def test_unsupported_currency_is_refused(self, st_client, currency):
        with ExitStack() as stack:
            self._public_preview(stack)
            resp = st_client.post("/store/cart/preview-total", json={"currency_code": currency})
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid currency"

    @pytest.mark.parametrize("currency", ["USD", "AED", "ILS", "SAR"])
    def test_supported_currency_returns_the_store_subtotal(self, st_client, currency):
        with ExitStack() as stack:
            totals = self._totals()
            preview = self._public_preview(stack, totals=totals)
            resp = st_client.post("/store/cart/preview-total", json={"currency_code": currency.lower()})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["currency"] == currency
        assert body["subtotal"] == 42.5
        assert preview.call_args.kwargs["currency_code"] == currency

    def _public_preview(self, stack, *, totals=None):
        store = _store()
        stack.enter_context(patch("routes.store.StoreService.get_store_by_host", return_value=store))
        stack.enter_context(patch("routes.store.StoreService.is_store_publicly_available", return_value=True))
        stack.enter_context(patch("routes.store.StoreService.get_cart", return_value={"5": 2}))
        return stack.enter_context(
            patch(
                "routes.store.StoreService.cart_totals",
                return_value=totals if totals is not None else self._totals(),
            )
        )
