"""Real coverage tests for services/store_coupon_service.py.

Targets optional-window normalization, inverted validity windows, the
one-sided window update path, and the blank-code release no-op.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from services.store_coupon_service import (
    StoreCouponService,
    _provided,
    _validate_window,
    _window_datetime,
)


class TestProvided:
    def test_blank_and_none_are_not_provided(self):
        assert _provided(None) is False
        assert _provided("") is False
        assert _provided("   ") is False

    def test_zero_and_values_are_provided(self):
        assert _provided(0) is True
        assert _provided(Decimal("0")) is True
        assert _provided("SAVE10") is True


class TestWindowDatetime:
    def test_blank_values_return_none(self):
        assert _window_datetime(None) is None
        assert _window_datetime("") is None
        assert _window_datetime("   ") is None

    def test_naive_datetime_is_made_aware(self):
        out = _window_datetime(datetime(2026, 6, 1, 10, 30))
        assert out.tzinfo is not None
        assert out.hour == 10

    def test_aware_datetime_is_returned_unchanged(self):
        stamp = datetime(2026, 6, 1, tzinfo=UTC)
        assert _window_datetime(stamp) is stamp

    def test_iso_string_with_zulu_is_aware(self):
        out = _window_datetime("2026-06-30T23:59:59Z")
        assert out.tzinfo is not None
        assert out.day == 30

    def test_invalid_string_is_rejected(self):
        with pytest.raises(ValueError, match="تاريخ صلاحية"):
            _window_datetime("not-a-date")

    def test_non_string_value_is_rejected(self):
        with pytest.raises(ValueError, match="تاريخ صلاحية"):
            _window_datetime(12345)


class TestValidateWindow:
    def test_inverted_window_is_rejected(self):
        with pytest.raises(ValueError, match="قبل نهايته"):
            _validate_window(datetime(2026, 7, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC))

    def test_ordered_window_is_accepted(self):
        assert _validate_window(datetime(2026, 6, 1, tzinfo=UTC), datetime(2026, 7, 1, tzinfo=UTC)) is None

    def test_half_open_windows_are_accepted(self):
        stamp = datetime(2026, 6, 1, tzinfo=UTC)
        assert _validate_window(stamp, None) is None
        assert _validate_window(None, stamp) is None


class TestUpdateCouponWindow:
    def _coupon(self):
        return SimpleNamespace(
            id=1,
            tenant_id=5,
            description=None,
            discount_percent=Decimal("10"),
            discount_amount=None,
            min_order_amount=None,
            max_uses=None,
            is_active=True,
            valid_from=None,
            valid_until=None,
        )

    def _patch_coupon(self, mocker, coupon):
        model = mocker.patch("services.store_coupon_service.StoreCoupon")
        model.query.filter_by.return_value.first.return_value = coupon
        mocker.patch("services.store_coupon_service.db.session.flush")
        return model

    def test_both_window_edges_updated(self, mocker):
        coupon = self._coupon()
        self._patch_coupon(mocker, coupon)

        out = StoreCouponService.update_coupon(
            1,
            5,
            {"valid_from": "2026-06-01T00:00:00", "valid_until": "2026-06-30T00:00:00Z"},
        )

        assert out.valid_from.tzinfo is not None
        assert out.valid_until.tzinfo is not None
        assert out.valid_from.day == 1
        assert out.valid_until.day == 30

    def test_only_until_edge_updated_keeps_existing_from(self, mocker):
        coupon = self._coupon()
        existing_from = datetime(2026, 5, 1, tzinfo=UTC)
        coupon.valid_from = existing_from
        self._patch_coupon(mocker, coupon)

        out = StoreCouponService.update_coupon(1, 5, {"valid_until": "2026-06-30T00:00:00Z"})

        assert out.valid_from is existing_from
        assert out.valid_until.tzinfo is not None

    def test_clearing_window_edge_is_allowed(self, mocker):
        coupon = self._coupon()
        coupon.valid_until = datetime(2026, 6, 30, tzinfo=UTC)
        self._patch_coupon(mocker, coupon)

        out = StoreCouponService.update_coupon(1, 5, {"valid_until": ""})

        assert out.valid_until is None


class TestReleaseUseBlankCode:
    def test_blank_code_never_touches_the_database(self, mocker):
        model = mocker.patch("services.store_coupon_service.StoreCoupon")
        model.normalize_code.return_value = ""
        session = mocker.patch("services.store_coupon_service.db.session")

        StoreCouponService.release_use("   ", 5)

        session.flush.assert_not_called()
        session.query.assert_not_called()
