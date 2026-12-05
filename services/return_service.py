import logging
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import current_app
from flask_babel import gettext

from extensions import db
from models import (
    Product,
    ProductReturn,
    ProductReturnLine,
    ProductSerial,
    Sale,
    SaleLine,
)
from services.gl_posting import post_or_fail
from services.gl_service import GLService
from services.stock_service import StockService
from utils.branching import branch_scope_id_for
from utils.gl_reference_types import GLRef
from utils.helpers import generate_number
from utils.tax_settings import should_post_vat_gl
from utils.tenanting import get_active_tenant_id, is_platform_owner, tenant_query

logger = logging.getLogger(__name__)


class ReturnService:
    GOOD_CONDITIONS = {"good", "sellable", "available"}
    DAMAGED_CONDITIONS = {"damaged", "defective", "bad"}

    @staticmethod
    def _normalize_condition(value):
        condition = (value or "good").strip().lower()
        if condition in ReturnService.GOOD_CONDITIONS:
            return "good"
        if condition in ReturnService.DAMAGED_CONDITIONS:
            return "damaged"
        raise ValueError(f"Unsupported return condition: {value}")

    @staticmethod
    def _optional_money(value, field_name="amount"):
        if value is None or value == "":
            return None
        try:
            amount = Decimal(str(value)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        except Exception:
            raise ValueError(f"{field_name} is invalid.")
        if amount < 0:
            raise ValueError(f"{field_name} cannot be negative.")
        return amount

    @staticmethod
    def _commission_reversal_total(sale_line, quantity, tenant_id) -> Decimal:
        """Partner commission for the returned share of a sale line.

        The per-partner computation in ``commission_gl_service`` is the single
        implementation: this total is exactly the sum of the partner shares it
        reverses, so the GL leg and the partner ledger cannot drift.
        """
        from services.commission_gl_service import partner_commission_reversal_amounts

        amounts = partner_commission_reversal_amounts(sale_line, quantity, tenant_id)
        return sum(amounts.values(), Decimal("0")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    @staticmethod
    def _line_tax_rate(sale_line, sale, tenant_id) -> Decimal:
        """Effective VAT rate for one returned line.

        Zero/exempt categories carry no VAT. A standard line reverses VAT only
        if the original sale actually carries frozen tax: the tenant's current
        VAT posting switch may have changed since that sale was posted and is
        not the source of truth for a credit note.
        """
        category = (getattr(sale_line, "tax_category", None) or "standard").strip().lower()
        if category in ("zero", "exempt"):
            return Decimal("0")
        frozen_tax = getattr(sale, "tax_amount", None)
        try:
            has_frozen_tax = Decimal(str(frozen_tax)) > Decimal("0")
        except (TypeError, ValueError, InvalidOperation):
            # No numeric tax recorded (legacy/incomplete sale object): the
            # rate frozen on the sale is the only remaining VAT signal.
            try:
                has_frozen_tax = Decimal(str(getattr(sale, "tax_rate", 0) or 0)) > Decimal("0")
            except (TypeError, ValueError, InvalidOperation):
                has_frozen_tax = False
        if not has_frozen_tax:
            return Decimal("0")
        try:
            return Decimal(str(getattr(sale, "tax_rate", 0) or 0))
        except (TypeError, ValueError, InvalidOperation):
            return Decimal("0")

    @staticmethod
    def _validate_sale_access(sale, user=None):
        if not user or not getattr(user, "is_authenticated", False):
            return

        active_tenant_id = get_active_tenant_id(user)
        platform_owner = is_platform_owner(user)

        if platform_owner:
            if active_tenant_id is not None and int(sale.tenant_id) != int(active_tenant_id):
                raise ValueError("Sale is outside the active tenant.")
        else:
            if active_tenant_id is None or int(sale.tenant_id) != int(active_tenant_id):
                raise ValueError("Sale is outside your tenant scope.")

        scoped_branch_id = branch_scope_id_for(user)
        if scoped_branch_id is not None and int(sale.branch_id or 0) != int(scoped_branch_id):
            raise ValueError("Sale is outside the allowed branch scope.")

        is_seller = getattr(user, "is_seller", None)
        if callable(is_seller) and is_seller() and int(sale.seller_id) != int(user.id):
            # POS Phase 4 — holders of the pos_return permission (register RMA)
            # may process returns for any seller's sale within their scope.
            # Fail-closed ``is True`` checks: dynamic mock attributes must NOT
            # silently grant the privilege.
            from models.enums import PermissionEnum

            has_permission = getattr(user, "has_permission", None)
            privileged = (getattr(user, "is_owner", None) is True) or (
                callable(has_permission) and has_permission(PermissionEnum.POS_RETURN) is True
            )
            if not privileged:
                raise ValueError("Seller cannot return another seller sale.")

    @staticmethod
    def _serials_from_line_data(line_data):
        from utils.serial_helpers import extract_serials

        return extract_serials(line_data)

    @staticmethod
    def _sale_line_sold_qty(sale_line) -> Decimal:
        return Decimal(str(sale_line.quantity or 0))

    # Only these two return states reduce the amount a customer still owes.
    # Rejected / pending returns must never move the sale's balance.
    APPROVED_RETURN_STATUSES = ("approved", "completed")

    @staticmethod
    def _scoped_returns_for_sale(sale, tenant_id):
        """Approved/completed returns for ``sale``, scoped to ``tenant_id``.

        The old code called ``db.session.expire(sale, ["returns"])`` so the
        unscoped ``Sale.returns`` backref would reload and pick up the newly
        created return. That discarded pending in-memory state and reloaded the
        relationship with no tenant-scoped loader option. Query the returns
        explicitly instead, with both the active tenant scope and an explicit
        tenant_id/sale_id/status filter.
        """
        return (
            tenant_query(ProductReturn)
            .filter(
                ProductReturn.sale_id == sale.id,
                ProductReturn.tenant_id == tenant_id,
                ProductReturn.status.in_(ReturnService.APPROVED_RETURN_STATUSES),
            )
            .all()
        )

    @staticmethod
    def _recalculate_payment_status_from_scoped_returns(sale, tenant_id):
        """Recalculate a sale's payment status using tenant-scoped returns.

        ``Sale.recalculate_payment_status()`` is the canonical implementation
        (balance, paid amounts, tolerance write-off, FX unwind). It reads
        ``sale.returns``, so hand it the filtered snapshot as a *committed*
        (loaded, not dirty) value and restore the previous loaded state
        afterwards. No ORM expiry state is touched and no unscoped relationship
        load is triggered mid-workflow.
        """
        scoped = ReturnService._scoped_returns_for_sale(sale, tenant_id)
        scoped_list = list(scoped)
        try:
            from sqlalchemy import inspect as sa_inspect
            from sqlalchemy.orm.attributes import set_committed_value
            from sqlalchemy.orm.state import InstanceState

            state = sa_inspect(sale)
            # A MagicMock test double auto-creates ``_sa_instance_state``, so a
            # truthy inspect() result alone does not prove a real ORM instance.
            if not isinstance(state, InstanceState):
                state = None
        except Exception:
            state = None
        if state is None:
            # Plain object / test double: a plain attribute swap is harmless.
            previous = getattr(sale, "returns", None)
            sale.returns = scoped_list
            try:
                sale.recalculate_payment_status()
            finally:
                sale.returns = previous
            return
        was_loaded = "returns" in state.dict
        previous = state.dict.get("returns")
        set_committed_value(sale, "returns", scoped_list)
        try:
            sale.recalculate_payment_status()
        finally:
            if was_loaded:
                set_committed_value(sale, "returns", previous)

    @staticmethod
    def create_return(
        sale_id,
        return_lines_data,
        user=None,
        user_id=None,
        notes=None,
        manual_refund_amount=None,
    ):
        try:
            sale = db.session.get(Sale, sale_id)
            if not sale:
                raise ValueError(f"Sale with ID {sale_id} not found.")

            ReturnService._validate_sale_access(sale, user)

            if sale.status == "cancelled":
                raise ValueError("Cannot create return for a cancelled sale.")
            if sale.status == "pending":
                raise ValueError("Cannot create return for a pending sale.")

            manual_refund_amount = ReturnService._optional_money(manual_refund_amount, "manual_refund_amount")

            tenant_id = sale.tenant_id
            processed_by = getattr(user, "id", None) or user_id
            return_number = generate_number(
                "R",
                ProductReturn,
                "return_number",
                branch_id=sale.branch_id,
                tenant_id=tenant_id,
            )

            product_return = ProductReturn(
                tenant_id=tenant_id,
                return_number=return_number,
                sale_id=sale.id,
                customer_id=sale.customer_id,
                branch_id=sale.branch_id,
                currency=sale.currency,
                exchange_rate=sale.exchange_rate,
                notes=notes,
                processed_by=processed_by,
                status="approved",
            )

            product_return.total_amount = Decimal("0")
            product_return.refund_amount = Decimal("0")
            product_return.amount_aed = Decimal("0")

            db.session.add(product_return)
            db.session.flush()

            total_gross_return = Decimal("0")
            total_net_return = Decimal("0")
            # Phase 4 — proportional promotional-discount reversal. The sale
            # posted promo discounts as Dr CAMPAIGN_DISCOUNT_EXPENSE against
            # full revenue; returns must credit that expense back in the same
            # proportion so GL parity with the original invoice is exact.
            total_promo_reversal = Decimal("0")
            total_line_tax = Decimal("0")
            promo_raw = sale.__dict__.get("promotion_discount_amount")
            sale_promo_total = Decimal(str(promo_raw)) if promo_raw else Decimal("0")
            sale_subtotal_for_promo = Decimal(str(sale.subtotal or 0))
            revenue_lines = []
            cost_lines = []
            lines_added = 0
            # Partner commissions reverse in the same proportion as the
            # returned quantity; the journal is posted once, after the
            # revenue/COGS legs, with the return as its reference.
            total_commission_reversal = Decimal("0")
            partner_commission_reversals: dict[int, Decimal] = {}

            for line_data in return_lines_data:
                sale_line_id = line_data.get("sale_line_id")
                try:
                    quantity = Decimal(str(line_data.get("quantity", 0) or 0))
                except Exception:
                    raise ValueError("Invalid return quantity.")

                if quantity <= 0:
                    continue

                sale_line = db.session.get(SaleLine, sale_line_id)
                if not sale_line:
                    raise ValueError(f"Sale line {sale_line_id} not found.")

                if sale_line.sale_id != sale.id:
                    raise ValueError(f"Sale line {sale_line_id} does not belong to sale {sale.id}.")

                if int(sale_line.tenant_id) != int(tenant_id):
                    raise ValueError("Sale line is outside tenant scope.")

                product = sale_line.product or db.session.get(Product, sale_line.product_id)
                if not product:
                    raise ValueError("Returned product was not found.")

                condition = ReturnService._normalize_condition(line_data.get("condition"))
                is_good = condition == "good"

                previous_returned = db.session.query(db.func.sum(ProductReturnLine.quantity)).join(
                    ProductReturn
                ).filter(ProductReturnLine.sale_line_id == sale_line.id).filter(
                    ProductReturn.status != "rejected"
                ).filter(ProductReturn.tenant_id == tenant_id).scalar() or Decimal("0")

                if (previous_returned + quantity) > sale_line.quantity:
                    raise ValueError(
                        f"Cannot return {quantity} of {product.name}. "
                        f"Already returned: {previous_returned}, Sold: {sale_line.quantity}."
                    )

                if product.has_serial_number:
                    if quantity != quantity.to_integral_value():
                        raise ValueError(
                            f"Product {product.name} requires a whole-number quantity because it uses serial numbers."
                        )

                    serials_to_return = ReturnService._serials_from_line_data(line_data)
                    from utils.serial_helpers import validate_serials

                    validate_serials(serials_to_return, product.name, int(quantity))

                    for serial_number in serials_to_return:
                        serial_obj = ProductSerial.query.filter_by(
                            product_id=sale_line.product_id,
                            serial_number=serial_number,
                            sale_line_id=sale_line.id,
                        ).first()

                        if not serial_obj:
                            raise ValueError(f"Serial {serial_number} is not linked to this sale line.")
                        if serial_obj.status != "sold":
                            raise ValueError(f"Serial {serial_number} is not sold and cannot be returned.")

                        serial_obj.status = "available" if is_good else "defective"
                        serial_obj.sale_line_id = None
                        serial_obj.warranty_start_date = None
                        serial_obj.warranty_end_date = None
                        db.session.add(serial_obj)
                else:
                    unexpected_serials = ReturnService._serials_from_line_data(line_data)
                    if unexpected_serials:
                        raise ValueError(f"Product {product.name} does not use serial numbers.")

                sold_qty = ReturnService._sale_line_sold_qty(sale_line)
                if sold_qty <= 0:
                    raise ValueError("Invalid sale line quantity.")

                effective_unit_price = (Decimal(str(sale_line.line_total or 0)) / sold_qty).quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
                line_total = (effective_unit_price * quantity).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

                sale_subtotal = Decimal(str(sale.subtotal or 0))
                if sale_subtotal > 0 and sale.discount_amount > 0:
                    discount_share = (line_total / sale_subtotal * Decimal(str(sale.discount_amount))).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP
                    )
                    net_line_return = line_total - discount_share
                else:
                    net_line_return = line_total

                if sale_subtotal > 0 and sale.shipping_cost > 0:
                    shipping_share = (line_total / sale_subtotal * Decimal(str(sale.shipping_cost))).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP
                    )
                    net_line_return += shipping_share

                promo_share = Decimal("0")
                if sale_subtotal_for_promo > 0 and sale_promo_total > 0:
                    promo_share = (line_total / sale_subtotal_for_promo * sale_promo_total).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP
                    )
                    total_promo_reversal += promo_share

                if net_line_return < Decimal("0"):
                    net_line_return = Decimal("0")

                # Per-line VAT: the returned line's own tax category decides
                # the rate (zero/exempt lines contribute no VAT), not the
                # sale-level rate applied to the whole return. When prices
                # include VAT the returned amount is already gross, so the
                # VAT slice is gross − gross/(1+rate), not rate on top.
                taxable_line = max(net_line_return - promo_share, Decimal("0"))
                line_rate = ReturnService._line_tax_rate(sale_line, sale, tenant_id)
                if line_rate > 0 and getattr(sale, "prices_include_vat", False) is True:
                    line_tax = taxable_line - taxable_line / (Decimal("1") + line_rate / Decimal("100"))
                else:
                    line_tax = taxable_line * line_rate / Decimal("100")
                total_line_tax += line_tax.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

                total_gross_return += line_total
                total_net_return += net_line_return

                return_line = ProductReturnLine(
                    tenant_id=tenant_id,
                    return_id=product_return.id,
                    sale_line_id=sale_line.id,
                    product_id=sale_line.product_id,
                    quantity=quantity,
                    unit_price=effective_unit_price,
                    line_total=line_total,
                    condition=condition,
                    notes=line_data.get("notes"),
                )
                db.session.add(return_line)
                lines_added += 1

                from services.commission_gl_service import partner_commission_reversal_amounts

                line_commission_reversals = partner_commission_reversal_amounts(sale_line, quantity, tenant_id)
                for partner_id, amount in line_commission_reversals.items():
                    partner_commission_reversals[partner_id] = (
                        partner_commission_reversals.get(partner_id, Decimal("0")) + amount
                    )
                total_commission_reversal += sum(line_commission_reversals.values(), Decimal("0"))

                if is_good:
                    StockService.create_movement(
                        product_id=sale_line.product_id,
                        quantity=quantity,
                        movement_type="return",
                        reference_type=GLRef.PRODUCT_RETURN,
                        reference_id=product_return.id,
                        notes=f"Return for Sale {sale.sale_number}",
                        warehouse_id=sale.warehouse_id,
                    )

                    # استخدام تكلفة COGS الأصلية من سجل التكلفة أولاً، ثم من بند الفاتورة، ثم من المنتج
                    original_cost = Decimal("0")
                    try:
                        from models import ProductCostHistory

                        cost_hist = (
                            ProductCostHistory.query.filter_by(
                                tenant_id=tenant_id,
                                product_id=sale_line.product_id,
                                warehouse_id=sale.warehouse_id,
                                movement_type="sale",
                                reference_type=GLRef.SALE,
                                reference_id=sale.id,
                            )
                            .order_by(ProductCostHistory.id.desc())
                            .first()
                        )
                        if cost_hist and cost_hist.movement_unit_cost:
                            original_cost = abs(Decimal(str(cost_hist.movement_unit_cost)))
                    except Exception:
                        logger.warning(
                            "Failed to fetch cost history for return cost calculation, product %s sale %s",
                            sale_line.product_id,
                            sale.id,
                            exc_info=True,
                        )
                    if original_cost <= Decimal("0"):
                        original_cost = Decimal(str(sale_line.cost_price or 0))
                    if original_cost <= Decimal("0"):
                        original_cost = Decimal(str(product.cost_price or 0))
                    cost_unit = original_cost
                    cost_value = (quantity * cost_unit).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

                    if cost_value > 0:
                        cost_lines.append(
                            {
                                "account": GLService.get_account_code_for_concept(
                                    "INVENTORY_ASSET",
                                    branch_id=product_return.branch_id,
                                    tenant_id=tenant_id,
                                ),
                                "concept_code": "INVENTORY_ASSET",
                                "debit": cost_value,
                                "credit": 0,
                                "description": gettext(f"إرجاع إلى المخزون - {product.name} (Inventory Restock)"),
                                "warehouse_id": sale.warehouse_id,
                            }
                        )
                        cost_lines.append(
                            {
                                "account": GLService.get_account_code_for_concept(
                                    "COGS",
                                    branch_id=product_return.branch_id,
                                    tenant_id=tenant_id,
                                ),
                                "concept_code": "COGS_REVERSAL",
                                "debit": 0,
                                "credit": cost_value,
                                "description": gettext(f"عكس تكلفة البضاعة المباعة - {product.name} (COGS Reversal)"),
                                "warehouse_id": sale.warehouse_id,
                            }
                        )

                    mwac_enabled = current_app.config.get("ENABLE_MWAC", False)
                    if mwac_enabled and tenant_id and sale.warehouse_id:
                        try:
                            from models import ProductWarehouseCost

                            query = ProductWarehouseCost.query.filter_by(
                                tenant_id=tenant_id,
                                product_id=sale_line.product_id,
                                warehouse_id=sale.warehouse_id,
                            )
                            from services.stock_service import _safe_for_update

                            pwc = _safe_for_update(
                                query,
                                label=f"PWC(return) p={sale_line.product_id} w={sale.warehouse_id}",
                            )
                            if pwc:
                                qty_decimal = Decimal(str(quantity))
                                old_qty = pwc.total_quantity
                                old_value = pwc.total_value
                                old_avg = pwc.average_cost
                                new_qty, new_value, new_avg = StockService._mwac_calc(
                                    old_qty, old_value, qty_decimal, cost_unit
                                )
                                pwc.total_quantity = new_qty
                                pwc.total_value = new_value
                                pwc.average_cost = new_avg
                                pwc.last_updated = datetime.now(UTC)
                                from models import ProductCostHistory

                                pch = ProductCostHistory(
                                    tenant_id=tenant_id,
                                    product_id=sale_line.product_id,
                                    warehouse_id=sale.warehouse_id,
                                    movement_type="return",
                                    reference_type=GLRef.PRODUCT_RETURN,
                                    reference_id=product_return.id,
                                    old_average_cost=(
                                        old_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if old_avg else None
                                    ),
                                    new_average_cost=new_avg,
                                    quantity_change=qty_decimal,
                                    old_total_quantity=old_qty,
                                    new_total_quantity=new_qty,
                                    old_total_value=old_value,
                                    new_total_value=new_value,
                                    movement_unit_cost=cost_unit,
                                )
                                db.session.add(pch)
                        except Exception:
                            # Fail loud. The COGS reversal post_or_fail sits
                            # above this block, outside the try, so the GL side is
                            # already guaranteed to have posted by the time we
                            # get here. Only the inventory-cost side is inside.
                            #
                            # This used to swallow everything except
                            # OperationalError and carry on, so the return
                            # committed with its GL reversal applied while
                            # ProductWarehouseCost kept the pre-return quantity
                            # and value, and no ProductCostHistory row existed to
                            # show it. Average cost then stayed wrong for every
                            # later sale of that product, and the audit trail had
                            # a permanent invisible hole.
                            #
                            # The OperationalError re-raise is kept but is now
                            # redundant rather than special: every failure here
                            # rolls back, including the lock failure it existed to
                            # protect.
                            current_app.logger.exception(
                                "MWAC update failed during return %s for product %s",
                                getattr(product_return, "id", None),
                                sale_line.product_id,
                            )
                            raise

            if lines_added == 0:
                raise ValueError("At least one returned item is required.")

            product_return.total_amount = total_gross_return.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

            auto_net_return_amount = total_net_return.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            # The customer only ever paid the net AFTER the promotional
            # discount; the tax at sale time was computed on that same base.
            # So the refund and its tax reversal exclude the promo share,
            # which is reversed separately against CAMPAIGN_DISCOUNT_EXPENSE.
            promo_reversal_amount = min(total_promo_reversal, auto_net_return_amount).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
            gross_customer_amount = auto_net_return_amount - promo_reversal_amount
            customer_net_return_amount = gross_customer_amount
            auto_tax_amount = total_line_tax.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            if getattr(sale, "prices_include_vat", False) is True:
                # Returned amounts are gross (VAT included): the customer
                # gets back exactly what was paid, split net + tax slice.
                customer_net_return_amount = gross_customer_amount - auto_tax_amount
            auto_gross_return_amount = customer_net_return_amount + auto_tax_amount

            requested_refund = None
            if manual_refund_amount is not None:
                # _optional_money has already validated and quantized this
                # value, so a second conversion cannot fail here.
                requested_refund = Decimal(str(manual_refund_amount))
                # A refund cannot exceed what the returned lines actually
                # represent. Without this cap a cashier with manage_sales can
                # mint arbitrary customer credit (and a matching revenue
                # reversal) from a single low-value return.
                requested_refund = max(Decimal("0"), min(requested_refund, auto_gross_return_amount))
            final_refund_amount = requested_refund if requested_refund is not None else auto_gross_return_amount
            if requested_refund is not None:
                blended_rate = (
                    (auto_tax_amount / customer_net_return_amount * Decimal("100"))
                    if customer_net_return_amount > 0
                    else Decimal("0")
                )
                if blended_rate > 0:
                    net_return_amount = (final_refund_amount / (Decimal("1") + blended_rate / Decimal("100"))).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP
                    )
                    tax_amount = final_refund_amount - net_return_amount
                else:
                    net_return_amount = final_refund_amount
                    tax_amount = Decimal("0")
            else:
                net_return_amount = (
                    auto_net_return_amount - auto_tax_amount
                    if getattr(sale, "prices_include_vat", False) is True
                    else auto_net_return_amount
                )
                tax_amount = auto_tax_amount

            product_return.refund_amount = final_refund_amount
            from utils.currency_utils import convert_and_quantize_aed

            exchange_rate = Decimal(str(product_return.exchange_rate or 1))
            product_return.amount_aed = convert_and_quantize_aed(
                final_refund_amount,
                product_return.currency,
                exchange_rate,
                tenant_id=getattr(product_return, "tenant_id", None),
            )

            if manual_refund_amount is not None:
                marker = f" | Manual refund override. Auto={auto_gross_return_amount} {product_return.currency}"
                product_return.notes = f"{product_return.notes or ''}{marker}"

            if net_return_amount > 0:
                revenue_lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "SALES_RETURNS",
                            branch_id=product_return.branch_id,
                            tenant_id=tenant_id,
                        ),
                        "concept_code": "SALES_RETURNS",
                        "debit": net_return_amount,
                        "credit": 0,
                        "description": gettext(
                            f"عكس إيراد مرتجع بيع {sale.sale_number} (Sales Return Revenue Reversal)"
                        ),
                    }
                )

            if tax_amount > Decimal("0"):
                # The sale's frozen tax decided the VAT leg; the live flag is
                # only diagnostic here and must never suppress its reversal.
                if not should_post_vat_gl(tenant_id):
                    logger.info(
                        "VAT posting flag is off, but return %s reverses VAT %s frozen on sale %s",
                        product_return.return_number,
                        tax_amount,
                        sale.sale_number,
                    )
                revenue_lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "VAT_OUTPUT",
                            branch_id=product_return.branch_id,
                            tenant_id=tenant_id,
                        ),
                        "concept_code": "VAT_OUTPUT",
                        "debit": tax_amount,
                        "credit": 0,
                        "description": gettext(f"عكس ضريبة مرتجع بيع {sale.sale_number} (Sales Return Tax Reversal)"),
                    }
                )

            # Phase 4 — reverse the promotional discount proportionally. Only
            # on the automatic path: a manual refund override is an operator
            # decision that absorbs any promo adjustment by definition.
            if promo_reversal_amount > 0 and manual_refund_amount is None:
                revenue_lines.append(
                    {
                        "account": GLService.get_account_code_for_concept(
                            "CAMPAIGN_DISCOUNT_REVERSAL",
                            branch_id=product_return.branch_id,
                            tenant_id=tenant_id,
                        ),
                        "concept_code": "CAMPAIGN_DISCOUNT_REVERSAL",
                        "debit": 0,
                        "credit": promo_reversal_amount,
                        "description": gettext(f"عكس خصم ترويجي مرتجع بيع {sale.sale_number}"),
                    }
                )

            if final_refund_amount > 0:
                revenue_lines.append(
                    {
                        "account": GLService.get_customer_credit_account(
                            sale.customer,
                            branch_id=product_return.branch_id,
                            tenant_id=tenant_id,
                        ),
                        "concept_code": GLService.get_customer_credit_concept(sale.customer),
                        "debit": 0,
                        "credit": final_refund_amount,
                        "description": gettext(f"تسوية رصيد عميل مرتجع بيع {sale.sale_number}"),
                    }
                )

            if revenue_lines:
                GLService.ensure_core_accounts(tenant_id=tenant_id)
                post_or_fail(
                    lines=revenue_lines,
                    description=gettext(
                        f"مرتجع بيع {product_return.return_number} للبيع {sale.sale_number} (Sales Return)"
                    ),
                    reference_type=GLRef.PRODUCT_RETURN,
                    reference_id=product_return.id,
                    currency=product_return.currency,
                    exchange_rate=product_return.exchange_rate,
                    branch_id=product_return.branch_id,
                    user_id=processed_by,
                    tenant_id=tenant_id,
                )
            if cost_lines:
                GLService.ensure_core_accounts(tenant_id=tenant_id)
                post_or_fail(
                    lines=cost_lines,
                    description=gettext(
                        f"عكس تكلفة مرتجع بيع {product_return.return_number} للبيع {sale.sale_number} (Sales Return COGS)"
                    ),
                    reference_type=GLRef.PRODUCT_RETURN,
                    reference_id=product_return.id,
                    exchange_rate=1.0,
                    branch_id=product_return.branch_id,
                    user_id=processed_by,
                    tenant_id=tenant_id,
                )

            # A zero refund is not a payout: there is no cash to fund a
            # commission clawback, so posting it would fabricate a partner
            # liability out of nothing.
            if total_commission_reversal > Decimal("0") and final_refund_amount > Decimal("0"):
                GLService.ensure_core_accounts(tenant_id=tenant_id)
                post_or_fail(
                    lines=[
                        {
                            "account": GLService.get_account_code_for_concept(
                                "PARTNER_CURRENT_ACCOUNT",
                                branch_id=product_return.branch_id,
                                tenant_id=tenant_id,
                            ),
                            "concept_code": "PARTNER_CURRENT_ACCOUNT",
                            "debit": total_commission_reversal,
                            "credit": 0,
                            "description": gettext(f"عكس عمولة شريك مرتجع بيع {product_return.return_number}"),
                        },
                        {
                            "account": GLService.get_account_code_for_concept(
                                "COMMISSION_EXPENSE",
                                branch_id=product_return.branch_id,
                                tenant_id=tenant_id,
                            ),
                            "concept_code": "COMMISSION_EXPENSE",
                            "debit": 0,
                            "credit": total_commission_reversal,
                            "description": gettext(f"عكس عمولة شريك مرتجع بيع {product_return.return_number}"),
                        },
                    ],
                    description=gettext(
                        f"عكس عمولة شريك مرتجع بيع {product_return.return_number} للبيع {sale.sale_number}"
                    ),
                    reference_type=GLRef.PARTNER_COMMISSION,
                    reference_id=product_return.id,
                    exchange_rate=1.0,
                    branch_id=product_return.branch_id,
                    user_id=processed_by,
                    tenant_id=tenant_id,
                )
                # The GL leg alone is half the picture: the partner's own
                # ledger and cached balance were credited by the sale and must
                # be debited by the same proportional amount, or the partner
                # statement keeps claiming a commission the books reversed.
                from services.commission_gl_service import reverse_partner_commissions

                reverse_partner_commissions(
                    tenant_id,
                    partner_commission_reversals,
                    reference_type="sale_return_commission",
                    reference_id=product_return.id,
                    notes=gettext(f"عكس عمولة شريك مرتجع بيع {product_return.return_number}"),
                )

            if sale.customer:
                sale.customer.apply_return(product_return.amount_aed)
                # Mirrors SaleService.cancel_sale: apply_return only moves the
                # balance, so the purchase statistic and its derived
                # classification must be reversed here as well.
                from decimal import Decimal as _D

                returned_aed = _D(str(product_return.amount_aed or 0))
                try:
                    current_total = _D(str(sale.customer.total_purchases or 0))
                except (TypeError, ValueError, InvalidOperation):
                    current_total = _D("0")
                sale.customer.total_purchases = max(current_total - returned_aed, _D("0"))
                sale.customer.update_classification()

            if hasattr(sale, "recalculate_payment_status"):
                ReturnService._recalculate_payment_status_from_scoped_returns(sale, tenant_id)

            try:
                db.session.flush()
            except Exception:
                raise

            # Statutory credit-note document (e-invoice) — pure computation,
            # same transaction as the return. Rollback propagates on failure.
            from services.einvoice_service import EInvoiceService

            EInvoiceService.generate_for_return(
                product_return,
                net_return_amount=net_return_amount,
                tax_amount=tax_amount,
                refund_amount=final_refund_amount,
            )

            return product_return

        except Exception as e:
            current_app.logger.error(f"Failed to create return: {e}")
            raise

    @staticmethod
    def get_scoped_returns_query(user, scoped_branch_id=None):
        """Build tenant/branch/seller scoped ProductReturn query for route listing."""
        query = ProductReturn.query.join(Sale, ProductReturn.sale_id == Sale.id)

        active_tenant_id = get_active_tenant_id(user)
        if active_tenant_id is not None:
            query = query.filter(Sale.tenant_id == active_tenant_id, ProductReturn.tenant_id == active_tenant_id)
        elif not is_platform_owner(user):
            query = query.filter(Sale.tenant_id < 0)
        else:
            query = query.filter(ProductReturn.tenant_id < 0)

        is_seller = getattr(user, "is_seller", None)
        if callable(is_seller) and is_seller():
            query = query.filter(Sale.seller_id == user.id)

        if scoped_branch_id is not None:
            query = query.filter(Sale.branch_id == scoped_branch_id)

        return query

    @staticmethod
    def search_sales_for_return(q, page, per_page, user):
        """Return paginated Sale candidates matching q for return creation."""
        from utils.helpers import format_currency
        from utils.tenanting import tenant_query

        # A confirmed sale can already have stock/GL posted and is returnable;
        # cancelled sales must never appear in the picker.
        query = tenant_query(Sale, user=user).filter(Sale.status.in_(("confirmed", "completed")))

        # Same visibility rule as get_scoped_returns_query: a seller only
        # searches their own sales, and a branch-scoped user only searches
        # sales in the branch they are scoped to.
        is_seller = getattr(user, "is_seller", None)
        if callable(is_seller) and is_seller():
            query = query.filter(Sale.seller_id == user.id)

        scoped_branch_id = branch_scope_id_for(user)
        if scoped_branch_id is not None:
            query = query.filter(Sale.branch_id == scoped_branch_id)

        query = query.filter(Sale.id == int(q)) if q.isdigit() else query.filter(Sale.sale_number.ilike(f"%{q}%"))

        pagination = query.order_by(Sale.sale_date.desc()).paginate(page=page, per_page=per_page, error_out=False)

        items = [
            {
                "id": s.id,
                "text": f"{s.sale_number} — {s.customer.name if s.customer else '—'} — {format_currency(s.total_amount or 0, s.currency)}",
                "sale_number": s.sale_number,
                "customer": s.customer.name if s.customer else "",
                "total": float(s.total_amount or 0),
                "currency": s.currency,
            }
            for s in pagination.items
        ]

        return items, pagination
