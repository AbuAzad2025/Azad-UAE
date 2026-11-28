"""Store coupon validation and application."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask_babel import gettext

from extensions import db
from models.store_coupon import StoreCoupon


def _provided(value) -> bool:
    """Form blanks and None mean 'not supplied'; a zero value is supplied."""
    return value is not None and (not isinstance(value, str) or value.strip() != "")


def _window_datetime(value):
    """Normalize an optional coupon validity input to an aware UTC datetime."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(gettext("تاريخ صلاحية الكوبون غير صالح.")) from None
    else:
        raise ValueError(gettext("تاريخ صلاحية الكوبون غير صالح."))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _validate_window(valid_from, valid_until):
    if valid_from and valid_until and valid_from > valid_until:
        raise ValueError(gettext("تاريخ بداية الكوبون يجب أن يكون قبل نهايته."))


class StoreCouponService:
    @staticmethod
    def list_for_tenant(tenant_id: int, *, active_only=False):
        q = StoreCoupon.query.filter_by(tenant_id=int(tenant_id))
        if active_only:
            q = q.filter_by(is_active=True)
        return q.order_by(StoreCoupon.created_at.desc()).all()

    @staticmethod
    def get_by_code(tenant_id: int, code: str) -> StoreCoupon | None:
        normalized = StoreCoupon.normalize_code(code)
        if not normalized:
            return None
        return StoreCoupon.query.filter_by(tenant_id=int(tenant_id), code=normalized).first()

    @staticmethod
    def validate_for_checkout(tenant_id: int, code: str, subtotal: Decimal) -> tuple[Decimal, StoreCoupon]:
        coupon = StoreCouponService.get_by_code(tenant_id, code)
        if not coupon:
            raise ValueError(gettext("كود الخصم غير صالح."))
        if not coupon.is_valid_now():
            raise ValueError(gettext("كود الخصم منتهٍ أو غير نشط."))

        subtotal = Decimal(str(subtotal or 0))
        min_order = Decimal(str(coupon.min_order_amount or 0))
        if min_order > 0 and subtotal < min_order:
            raise ValueError(gettext(f"الحد الأدنى للطلب لتطبيق الكوبون: {min_order}"))

        discount = Decimal("0")
        if coupon.discount_percent and Decimal(str(coupon.discount_percent)) > 0:
            discount = (subtotal * (Decimal(str(coupon.discount_percent)) / Decimal("100"))).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
        elif coupon.discount_amount and Decimal(str(coupon.discount_amount)) > 0:
            discount = Decimal(str(coupon.discount_amount))

        if discount <= Decimal("0"):
            raise ValueError(gettext("كوبون غير صالح — لا يوجد خصم."))
        if discount > subtotal:
            discount = subtotal
        return discount, coupon

    @staticmethod
    def create_coupon(tenant_id: int, data: dict) -> StoreCoupon:
        code = StoreCoupon.normalize_code(data.get("code") or "")
        if len(code) < 3:
            raise ValueError(gettext("رمز الكوبون قصير جداً."))
        if StoreCouponService.get_by_code(tenant_id, code):
            raise ValueError(gettext("الكود مستخدم مسبقاً."))

        pct = data.get("discount_percent")
        amt = data.get("discount_amount")
        # Blank form inputs arrive as "" — they are not a discount choice.
        pct_provided = _provided(pct)
        amt_provided = _provided(amt)
        if pct_provided and amt_provided:
            raise ValueError(gettext("حدد نسبة أو مبلغ خصم، لا كلاهما."))
        if not pct_provided and not amt_provided:
            raise ValueError(gettext("حدد نسبة أو مبلغ خصم."))
        pct_decimal = None
        amt_decimal = None
        if pct_provided:
            pct_decimal = Decimal(str(pct))
            if pct_decimal <= Decimal("0") or pct_decimal > Decimal("100"):
                raise ValueError(gettext("نسبة الخصم يجب أن تكون بين 0.01 و 100."))
        if amt_provided:
            amt_decimal = Decimal(str(amt))
            if amt_decimal <= Decimal("0"):
                raise ValueError(gettext("مبلغ الخصم يجب أن يكون أكبر من صفر."))

        valid_from = _window_datetime(data.get("valid_from"))
        valid_until = _window_datetime(data.get("valid_until"))
        _validate_window(valid_from, valid_until)

        coupon = StoreCoupon(
            tenant_id=int(tenant_id),
            code=code,
            description=(data.get("description") or "").strip() or None,
            discount_percent=pct_decimal,
            discount_amount=amt_decimal,
            min_order_amount=(Decimal(str(data["min_order_amount"])) if data.get("min_order_amount") else None),
            max_uses=int(data["max_uses"]) if data.get("max_uses") else None,
            is_active=bool(data.get("is_active", True)),
            valid_from=valid_from,
            valid_until=valid_until,
        )
        db.session.add(coupon)
        db.session.flush()

        return coupon

    @staticmethod
    def update_coupon(coupon_id: int, tenant_id: int, data: dict) -> StoreCoupon:
        coupon = StoreCoupon.query.filter_by(id=int(coupon_id), tenant_id=int(tenant_id)).first()
        if not coupon:
            raise ValueError(gettext("الكوبون غير موجود."))
        if data.get("description") is not None:
            coupon.description = (data.get("description") or "").strip() or None

        pct_provided = "discount_percent" in data
        amt_provided = "discount_amount" in data
        if pct_provided and amt_provided:
            raise ValueError(gettext("حدد نسبة أو مبلغ خصم، لا كلاهما."))
        if pct_provided:
            pct_raw = data["discount_percent"]
            if pct_raw is not None and str(pct_raw).strip():
                pct_decimal = Decimal(str(pct_raw))
                if pct_decimal <= Decimal("0") or pct_decimal > Decimal("100"):
                    raise ValueError(gettext("نسبة الخصم يجب أن تكون بين 0.01 و 100."))
                if coupon.discount_amount is not None:
                    raise ValueError(gettext("لا يمكن تعيين نسبة خصم عندما يكون هناك مبلغ خصم موجود."))
                coupon.discount_percent = pct_decimal
            else:
                coupon.discount_percent = None
        if amt_provided:
            amt_raw = data["discount_amount"]
            if amt_raw is not None and str(amt_raw).strip():
                amt_decimal = Decimal(str(amt_raw))
                if amt_decimal <= Decimal("0"):
                    raise ValueError(gettext("مبلغ الخصم يجب أن يكون أكبر من صفر."))
                if coupon.discount_percent is not None:
                    raise ValueError(gettext("لا يمكن تعيين مبلغ خصم عندما تكون هناك نسبة خصم موجودة."))
                coupon.discount_amount = amt_decimal
            else:
                coupon.discount_amount = None
        if "valid_from" in data or "valid_until" in data:
            valid_from = _window_datetime(data.get("valid_from")) if "valid_from" in data else coupon.valid_from
            valid_until = _window_datetime(data.get("valid_until")) if "valid_until" in data else coupon.valid_until
            _validate_window(valid_from, valid_until)
            coupon.valid_from = valid_from
            coupon.valid_until = valid_until
        if "min_order_amount" in data:
            coupon.min_order_amount = Decimal(str(data["min_order_amount"])) if data.get("min_order_amount") else None
        if "max_uses" in data:
            coupon.max_uses = int(data["max_uses"]) if data.get("max_uses") else None
        if "is_active" in data:
            coupon.is_active = bool(data.get("is_active"))
        db.session.flush()

        return coupon

    @staticmethod
    def mark_used(coupon: StoreCoupon):
        result = (
            db.session.query(StoreCoupon)
            .filter(
                StoreCoupon.id == coupon.id,
                db.or_(
                    StoreCoupon.max_uses.is_(None),
                    StoreCoupon.used_count < StoreCoupon.max_uses,
                ),
            )
            .update(
                {StoreCoupon.used_count: StoreCoupon.used_count + 1},
                synchronize_session=False,
            )
        )
        if result == 0:
            raise ValueError(gettext("كود الخصم تجاوز الحد الأقصى للاستخدام."))
        db.session.flush()

    @staticmethod
    def release_use(coupon_code: str, tenant_id: int):
        # Atomic decrement: a concurrent release/cancel cannot both undo the
        # same use. The row lock taken by the conditional UPDATE serializes
        # them, and the WHERE guard keeps used_count from going negative.
        code = StoreCoupon.normalize_code(coupon_code)
        if not code:
            return
        (
            db.session.query(StoreCoupon)
            .filter(
                StoreCoupon.tenant_id == int(tenant_id),
                StoreCoupon.code == code,
                StoreCoupon.used_count > 0,
            )
            .update(
                {StoreCoupon.used_count: StoreCoupon.used_count - 1},
                synchronize_session=False,
            )
        )
        db.session.flush()
