import logging
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import current_app
from flask_babel import gettext
from flask_login import current_user
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from extensions import db
from models import (
    Product,
    ProductCostHistory,
    ProductWarehouseCost,
    StockMovement,
    Warehouse,
)
from models.warehouse import ProductWarehouseStock
from services.stock_batch_service import StockBatchService
from utils.branching import get_accessible_warehouse_ids, get_branch_stock_map
from utils.gl_reference_types import GLRef
from utils.gl_tenant import assert_caller_tenant
from utils.logger import log_financial

logger = logging.getLogger(__name__)

import random
import time

_MAX_LOCK_RETRIES = 3
_BASE_LOCK_RETRY_DELAY = 0.02  # 20ms base delay

# A raw StockMovement carries quantity only. A stock-sync payload is the only
# caller that creates movements without a document behind them (no sale, no
# purchase, no stocktake), so it is the only caller that has to supply the
# valuation itself. These are the movement types that move value on/off the
# shelf; ``transfer`` (net-zero between warehouses) and ``test_store_setup``
# (a test fixture) are deliberately absent and are refused by
# ``value_synced_movement`` rather than silently moved with no GL and no MWAC.
SYNC_VALUE_BEARING_MOVEMENT_TYPES = frozenset(
    {
        "purchase",
        "sale",
        "adjustment",
        "return",
        "damage",
        "maintenance",
        "maintenance_return",
    }
)

# A raw synced issue has no document to carry a price. For a sale / return /
# maintenance the only honest unit cost is the MWAC already sitting on that
# shelf; a payload cost is a retail or external figure and must never re-price
# the warehouse. Count adjustments (and damage write-offs) are the exception:
# the operator supplies the valuation there.
SHELF_PRICED_ISSUE_TYPES = frozenset({"sale", "return", "maintenance", "maintenance_return"})


def _valuation_concepts_for_movement(movement_type):
    """The non-inventory counterpart concept for a value-bearing movement.

    A synced sale is a cost of goods sold, and a synced return is a contra
    revenue — posting either to the stocktake adjustment accounts made the
    adjustment report absorb the whole day's POS turnover while COGS and sales
    returns stayed at zero. Count adjustments keep the old loss/gain accounts.
    """
    mt = (movement_type or "").lower()
    if mt == "sale":
        return "COGS", "SALES_RETURNS"
    if mt == "return":
        return "SALES_RETURNS", "SALES_RETURNS"
    return "INVENTORY_ADJUSTMENT_LOSS", "INVENTORY_ADJUSTMENT_GAIN"


def _missing_cost_error(product):
    """One refusal message for every path that cannot value a stock movement."""
    name = getattr(product, "name", None) or getattr(product, "id", None) or "?"
    return ValueError(
        gettext(f"لا يمكن تسوية مخزون منتج بدون سعر تكلفة: {name}. أدخل سعر التكلفة أولاً ثم أعد التسوية.")
    )


def _as_positive_cost(raw):
    """Parse a caller-supplied cost, returning None when it is not usable."""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if value > 0 else None


def _safe_for_update(query, label="row"):
    """Execute SELECT … FOR UPDATE NOWAIT with savepoint-based retry.

    Uses NOWAIT to fail fast when the lock is held by another transaction,
    then retries with exponential backoff + jitter to reduce contention.
    Each attempt runs in its own savepoint so a lock failure rolls back
    only the savepoint, not the caller's transaction — without it, a single
    contention abort would poison the whole checkout.
    """
    for attempt in range(1, _MAX_LOCK_RETRIES + 1):
        savepoint = db.session.begin_nested()
        try:
            result = query.with_for_update(nowait=True).first()
            savepoint.commit()
            return result
        except OperationalError as e:
            savepoint.rollback()
            # Check if it's a lock-not-available error (PostgreSQL error code 55P03)
            # or a deadlock detected error (PostgreSQL error code 40P01)
            is_lock_error = (
                getattr(e, "pgcode", None) in ("55P03", "40P01")
                or "could not obtain lock" in str(e).lower()
                or "deadlock detected" in str(e).lower()
            )
            if not is_lock_error:
                # Re-raise non-lock errors immediately
                raise
            if attempt == _MAX_LOCK_RETRIES:
                current_app.logger.critical(
                    "Row-level lock acquisition failed after %d attempts for %s — aborting to prevent MWAC race condition.",
                    _MAX_LOCK_RETRIES,
                    label,
                )
                raise
            current_app.logger.warning(
                "Lock contention on %s (attempt %d/%d) — retrying after backoff.",
                label,
                attempt,
                _MAX_LOCK_RETRIES,
            )
            # Exponential backoff with jitter: 50ms, 100ms, 200ms, 400ms, 800ms + random 0-50ms
            delay = _BASE_LOCK_RETRY_DELAY * (2 ** (attempt - 1)) + random.uniform(0, 0.05)  # nosec B311
            time.sleep(delay)
    raise RuntimeError(f"Failed to acquire row lock for {label}")  # pragma: no cover


class _MWACHelper:
    """Pure MWAC math — no DB, no models, no side effects."""

    @staticmethod
    def calc(
        old_qty: Decimal, old_value: Decimal, change_qty: Decimal, unit_cost: Decimal
    ) -> tuple[Decimal, Decimal, Decimal]:
        new_qty = old_qty + change_qty
        new_value = old_value + (change_qty * unit_cost)
        new_avg: Decimal = (
            (new_value / new_qty).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if new_qty != 0 else Decimal("0")
        )
        return new_qty, new_value, new_avg


def _resolve_gl_concept_account(concept_code, fallback_account_code, tenant_id=None):
    """Resolve a stock GL concept through the tenant's mapping, never by guess.

    ``fallback_account_code`` is kept for signature compatibility and for the
    explicit boot/seed callers that have no concept to resolve. A concept must
    resolve through GLAccountMapping or the caller must refuse: silently using
    a hardcoded code is how a stock posting lands in another tenant's account.
    """
    from services.gl_account_resolver import (
        GLMappingError,
        is_dynamic_gl_mapping_enabled,
        resolve_gl_account,
    )

    if concept_code:
        if not tenant_id:
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=None,
                issue="Tenant is required to resolve a stock GL concept.",
            )
        if not is_dynamic_gl_mapping_enabled():
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=None,
                issue="ENABLE_DYNAMIC_GL_MAPPING is disabled; refusing the legacy account fallback.",
            )
        try:
            resolved = resolve_gl_account(tenant_id=tenant_id, concept_code=concept_code)
        except GLMappingError:
            raise
        except Exception:
            logger.error(
                "Dynamic GL mapping failed for concept %s (tenant %s) - refusing the posting",
                concept_code,
                tenant_id,
                exc_info=True,
            )
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=None,
                issue="dynamic mapping failure",
            ) from None
        if resolved is None:
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=None,
                issue="No GL account mapping resolved for this stock concept.",
            )
        # resolve_gl_account returns the GLAccount row, whose code lives in
        # ``code``; ``account_code`` is the GLAccountMapping's attribute.
        return resolved.code
    # No concept at all: an explicit boot/seed caller may use the hardcoded code.
    return fallback_account_code


class StockService:
    @staticmethod
    def _mwac_calc(old_qty, old_value, change_qty, unit_cost):
        return _MWACHelper.calc(old_qty, old_value, change_qty, unit_cost)

    @staticmethod
    def _align_mwac_at_zero(new_qty, new_value, new_avg):
        """Keep the MWAC triple consistent when a movement empties the shelf.

        Rounding over several receipts/issues can leave a phantom 0.001 of
        value (or a stale average) at zero quantity; the next receipt then
        divides that phantom into its base and every later issue is priced
        from a number no document ever posted.
        """
        if new_qty == 0:
            return new_qty, Decimal("0"), Decimal("0")
        return new_qty, new_value, new_avg

    @staticmethod
    def add_stock(
        product_id,
        quantity,
        reference_type=None,
        reference_id=None,
        notes=None,
        warehouse_id=None,
    ):
        return StockService.create_movement(
            product_id=product_id,
            quantity=abs(Decimal(str(quantity))),
            movement_type="purchase",
            reference_type=reference_type,
            reference_id=reference_id,
            notes=notes,
            warehouse_id=warehouse_id,
        )

    @staticmethod
    def remove_stock(
        product_id,
        quantity,
        reference_type=None,
        reference_id=None,
        notes=None,
        warehouse_id=None,
    ):
        return StockService.create_movement(
            product_id=product_id,
            quantity=-abs(Decimal(str(quantity))),
            movement_type="sale",
            reference_type=reference_type,
            reference_id=reference_id,
            notes=notes,
            warehouse_id=warehouse_id,
        )

    @staticmethod
    def _post_adjustment_gl(movement, unit_cost=None, reference_type=None):
        """Post the GL leg of a valued stock movement.

        ``adjust_stock`` calls this with no cost and it values at
        ``product.cost_price``. The stock-sync path passes the same cost it used
        for the MWAC update and the sync's own reference type, so the ledger and
        the warehouse valuation can never disagree about a movement. The posting
        itself (concept resolution, branch, ``post_or_fail``, no commit) is
        unchanged.
        """
        from services.gl_posting import post_or_fail
        from services.gl_service import GLService

        product = db.session.get(Product, movement.product_id)
        if not product:
            # The product is gone, so there is nothing to value the movement
            # against. Refuse rather than silently leaving the ledger behind.
            raise ValueError(gettext(f"لا يمكن تسوية مخزون منتج غير موجود: {movement.product_id}"))
        raw_cost = unit_cost if unit_cost is not None else product.cost_price
        if raw_cost is None or str(raw_cost).strip() == "" or Decimal(str(raw_cost)) <= 0:
            # Previously an early return: the movement was written, the quantity
            # changed, and no journal entry was created - with no exception, no
            # log, and no sign anywhere that the books had been left out of step
            # with the shelf. adjust_stock reported success.
            #
            # An adjustment cannot be valued without a cost, and posting zero is
            # worse than refusing: it would move the quantity and leave the
            # inventory asset untouched, which reads as agreement in a trial
            # balance and is not. The stocktake operator is the only person who
            # can supply the missing cost, so the adjustment is refused and they
            # are told which product needs it.
            raise ValueError(
                gettext(
                    f"لا يمكن تسوية مخزون منتج بدون سعر تكلفة: {product.name}. أدخل سعر التكلفة أولاً ثم أعد التسوية."
                )
            )
        cost_value = (abs(Decimal(str(movement.quantity))) * Decimal(str(raw_cost))).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_UP
        )
        if cost_value <= 0:
            return
        warehouse = (
            db.session.get(Warehouse, movement.warehouse_id) if getattr(movement, "warehouse_id", None) else None
        )
        tenant_id = (movement.tenant_id if movement is not None else None) or (
            product.tenant_id if product is not None else None
        )
        # The chart comes first. A concept is resolved against the tenant's
        # own chart and mapping, so a tenant that has neither yet cannot be
        # resolved against - it would be refused before it was ever given
        # one. Provisioning after the resolves (which is what this did) asks
        # the resolver a question the tenant cannot answer yet, and the
        # adjustment answers 500 instead of working.
        GLService.ensure_core_accounts(tenant_id=tenant_id)
        branch_id = warehouse.branch_id if warehouse else None
        issue_concept, receipt_concept = _valuation_concepts_for_movement(movement.movement_type)
        asset_account = GLService.get_account_code_for_concept(
            "INVENTORY_ASSET", tenant_id=tenant_id, branch_id=branch_id
        )

        if Decimal(str(movement.quantity)) < 0:
            # Resolve only the leg being posted: a sale issue needs COGS, and
            # asking the resolver for the unused sales-return concept would
            # refuse on a tenant that has no return mapping yet.
            issue_account = GLService.get_account_code_for_concept(
                issue_concept, tenant_id=tenant_id, branch_id=branch_id
            )
            lines = [
                {
                    "account": issue_account,
                    "concept_code": issue_concept,
                    "debit": cost_value,
                    "credit": 0,
                    "description": f"{issue_concept} - {product.name}",
                    "warehouse_id": movement.warehouse_id,
                },
                {
                    "account": asset_account,
                    "concept_code": "INVENTORY_ASSET",
                    "debit": 0,
                    "credit": cost_value,
                    "description": f"Stock Decrease - {product.name}",
                    "warehouse_id": movement.warehouse_id,
                },
            ]
        else:
            receipt_account = GLService.get_account_code_for_concept(
                receipt_concept, tenant_id=tenant_id, branch_id=branch_id
            )
            lines = [
                {
                    "account": asset_account,
                    "concept_code": "INVENTORY_ASSET",
                    "debit": cost_value,
                    "credit": 0,
                    "description": f"Stock Increase - {product.name}",
                    "warehouse_id": movement.warehouse_id,
                },
                {
                    "account": receipt_account,
                    "concept_code": receipt_concept,
                    "debit": 0,
                    "credit": cost_value,
                    "description": f"{receipt_concept} - {product.name}",
                    "warehouse_id": movement.warehouse_id,
                },
            ]
        branch_id = warehouse.branch_id if warehouse else None
        post_or_fail(
            lines=lines,
            description=f"Stock Adjustment - {product.name}",
            reference_type=reference_type or movement.reference_type or GLRef.STOCK_ADJUSTMENT,
            reference_id=movement.id,
            branch_id=branch_id,
            tenant_id=tenant_id,
        )

    @staticmethod
    def _resolve_adjustment_unit_cost(product, warehouse, qty, unit_cost):
        """Cost a manual count: operator cost for a receipt, shelf cost for an issue.

        A surplus is a real receipt at a price only the stocktaker knows, so
        the operator's ``unit_cost`` is used for both MWAC and the GL. A
        shortage is an issue of units already on the shelf: pricing it from a
        payload would let a stale or retail figure rewrite the warehouse's
        average cost, so it is always taken from ``ProductWarehouseCost``.
        """
        if qty > 0:
            raw = unit_cost if unit_cost is not None else (product.cost_price if product is not None else None)
            cost = _as_positive_cost(raw)
            if cost is None:
                raise _missing_cost_error(product)
            return cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        if warehouse is not None:
            pwc = _safe_for_update(
                ProductWarehouseCost.query.filter_by(
                    tenant_id=product.tenant_id if product is not None else None,
                    product_id=product.id if product is not None else None,
                    warehouse_id=warehouse.id,
                ),
                label=f"PWC(adjust issue) p={getattr(product, 'id', None)} w={warehouse.id}",
            )
            if pwc is not None:
                cost = _as_positive_cost(pwc.average_cost)
                if cost is not None:
                    return cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        # No shelf valuation yet: the product's own standard cost is the only
        # non-payload figure available. Anything else refuses loudly.
        cost = _as_positive_cost(product.cost_price if product is not None else None)
        if cost is None:
            raise _missing_cost_error(product)
        return cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

    @staticmethod
    def adjust_stock(
        product_id,
        quantity,
        notes=None,
        warehouse_id=None,
        reference_type=None,
        reference_id=None,
        unit_cost=None,
    ):
        """Apply a manual stock count.

        The shelf quantity, the warehouse valuation and the GL all move on the
        same unit cost, inside the caller's ``atomic_transaction``; this method
        never commits. MWAC helpers write the immutable ``ProductCostHistory``.
        """
        try:
            movement = StockService.create_movement(
                product_id=product_id,
                quantity=Decimal(str(quantity)),
                movement_type="adjustment",
                notes=notes,
                warehouse_id=warehouse_id,
                reference_type=reference_type or GLRef.STOCK_ADJUSTMENT,
                reference_id=reference_id,
            )
            qty = Decimal(str(movement.quantity))
            product = db.session.get(Product, product_id)
            if product is None:
                # A real create_movement already refused an unknown product.
                # Keep the legacy refusal inside the GL path for callers that
                # stub the movement; never invent a valuation here.
                StockService._post_adjustment_gl(movement, unit_cost=unit_cost)
                return movement

            warehouse = (
                db.session.get(Warehouse, movement.warehouse_id) if getattr(movement, "warehouse_id", None) else None
            )
            cost = StockService._resolve_adjustment_unit_cost(product, warehouse, qty, unit_cost)
            tenant_id = product.tenant_id
            if qty > 0:
                StockService._update_wac_on_receipt(
                    tenant_id=tenant_id,
                    product_id=product.id,
                    warehouse_id=movement.warehouse_id,
                    received_qty=qty,
                    unit_cost_aed=cost,
                    reference_type=reference_type or GLRef.STOCK_ADJUSTMENT,
                    reference_id=movement.id,
                    movement_type="adjustment",
                )
            else:
                StockService._decrement_wac_on_issue(
                    tenant_id=tenant_id,
                    product_id=product.id,
                    warehouse_id=movement.warehouse_id,
                    issued_qty=abs(qty),
                    unit_cost=cost,
                    movement_type="adjustment",
                    reference_type=reference_type or GLRef.STOCK_ADJUSTMENT,
                    reference_id=movement.id,
                )
            StockService._post_adjustment_gl(movement, unit_cost=cost)
            return movement
        except Exception as e:
            current_app.logger.error(f"Failed stock adjustment: {e}")
            raise

    @staticmethod
    def add_opening_stock(product_id, quantity, notes=None, warehouse_id=None, cost_price=None):
        from models import Product, Warehouse
        from services.gl_posting import post_or_fail
        from services.gl_service import GLService

        qty = Decimal(str(quantity))
        movement = StockService.create_movement(
            product_id=product_id,
            quantity=qty,
            movement_type="purchase",
            notes=notes or gettext("مخزون افتتاحي"),
            warehouse_id=warehouse_id,
            reference_type=GLRef.PRODUCT_CREATION,
        )

        product = db.session.get(Product, product_id)
        if not product:
            return movement

        # The valuation is as real as a purchase receipt: an opening quantity
        # with no ProductWarehouseCost row made maintenance refuse the part
        # ("لا يوجد متوسط تكلفة") and left COGS on its fallback. Explicit
        # cost wins; the product's recorded cost is the canonical default.
        raw_cost = cost_price if cost_price is not None else product.cost_price
        if raw_cost is None or str(raw_cost).strip() == "":
            # Nothing to value the goods at: no explicit cost and none recorded
            # on the product. The quantity is still real stock, so it is
            # recorded, but this is never silent - the missing valuation is
            # logged and the caller sees it in the cost reports.
            current_app.logger.warning(
                "Opening stock for product %s has no cost; quantity recorded without valuation", product.id
            )
            return movement
        unit_cost = Decimal(str(raw_cost))
        if not unit_cost.is_finite() or unit_cost < Decimal("0"):
            raise ValueError(gettext(f"سعر تكلفة المخزون الافتتاحي غير صالح للمنتج: {product.name}"))
        unit_cost = unit_cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        tenant_id = product.tenant_id if product is not None else None
        warehouse = db.session.get(Warehouse, movement.warehouse_id) if movement.warehouse_id else None
        if movement.warehouse_id:
            StockService._update_wac_on_receipt(
                tenant_id=tenant_id,
                product_id=product_id,
                warehouse_id=movement.warehouse_id,
                received_qty=qty,
                unit_cost_aed=unit_cost,
                reference_type=GLRef.PRODUCT_CREATION,
                reference_id=product.id,
                movement_type="opening",
            )

        cost_value = (qty * unit_cost).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if cost_value > 0:
            # The chart comes before the resolves here too: the opening
            # stock lines name concepts, and a concept is resolved
            # against the tenant's chart and mapping.
            GLService.ensure_core_accounts(tenant_id=tenant_id)
            branch_id = warehouse.branch_id if warehouse else None
            asset_account = GLService.get_account_code_for_concept(
                "INVENTORY_ASSET", tenant_id=tenant_id, branch_id=branch_id
            )
            equity_account = GLService.get_account_code_for_concept(
                "OPENING_BALANCE_EQUITY", tenant_id=tenant_id, branch_id=branch_id
            )
            post_or_fail(
                lines=[
                    {
                        "account": asset_account,
                        "concept_code": "INVENTORY_ASSET",
                        "debit": cost_value,
                        "credit": 0,
                        "description": gettext(f"مخزون افتتاحي - {product.name}"),
                        "warehouse_id": movement.warehouse_id,
                    },
                    {
                        "account": equity_account,
                        "concept_code": "OPENING_BALANCE_EQUITY",
                        "debit": 0,
                        "credit": cost_value,
                        "description": gettext(f"مخزون افتتاحي - {product.name}"),
                        "warehouse_id": movement.warehouse_id,
                    },
                ],
                description=gettext(f"مخزون افتتاحي - {product.name}"),
                reference_type=GLRef.PRODUCT_CREATION,
                reference_id=product.id,
                branch_id=branch_id,
                tenant_id=tenant_id,
            )
        return movement

    @staticmethod
    def value_synced_movement(movement, *, product=None, warehouse=None, unit_cost=None):
        """Value a movement created by the inbound POS stock-sync.

        ``create_movement`` deliberately only moves quantity: every other caller
        (purchases, sales, adjustments, opening stock) adds the valuation and the
        GL entry afterwards. Stock-sync has no document behind it, so it has to
        do the same here inside the caller's ``atomic_transaction`` — otherwise
        a synced sale/purchase changes the shelf while the inventory GL and
        ``ProductWarehouseCost`` stay behind. This method never commits.

        A movement type that cannot be valued safely is refused explicitly; a
        quantity-only movement must never be allowed to commit looking like a
        successful sync.
        """
        from services.gl_posting import post_or_fail
        from services.gl_service import GLService

        movement_type = (getattr(movement, "movement_type", None) or "").lower()
        if movement_type not in SYNC_VALUE_BEARING_MOVEMENT_TYPES:
            raise ValueError(
                f"Cannot value stock-sync movement type '{movement_type or 'unknown'}': "
                f"only {', '.join(sorted(SYNC_VALUE_BEARING_MOVEMENT_TYPES))} change inventory value."
            )

        qty = Decimal(str(movement.quantity))
        if qty == 0:
            # Zero quantity moves no value; there is nothing to post.
            return movement

        product = product if product is not None else db.session.get(Product, movement.product_id)
        if product is None:
            raise ValueError(f"Cannot value stock-sync movement: product #{movement.product_id} not found")
        warehouse = (
            warehouse
            if warehouse is not None
            else (db.session.get(Warehouse, movement.warehouse_id) if getattr(movement, "warehouse_id", None) else None)
        )
        tenant_id = product.tenant_id
        branch_id = warehouse.branch_id if warehouse is not None else None
        sync_label = f"POS stock sync {movement_type}"

        # Cost precedence for a receipt: an explicit payload cost, then the
        # product's standard cost. For an issue of a sold/returned/consumed
        # unit the payload is never a valuation: the MWAC already on that shelf
        # is. Only count adjustments may carry their own cost. Without any
        # cost there is no honest value to post, so refuse instead of zero.
        resolved_cost = unit_cost
        if qty < 0:
            if movement_type in SHELF_PRICED_ISSUE_TYPES:
                resolved_cost = None
            if resolved_cost is None and warehouse is not None:
                pwc = ProductWarehouseCost.query.filter_by(
                    tenant_id=tenant_id, product_id=product.id, warehouse_id=warehouse.id
                ).first()
                if pwc is not None and (pwc.total_quantity or 0) > 0 and pwc.average_cost:
                    resolved_cost = pwc.average_cost
        if resolved_cost is None:
            resolved_cost = product.cost_price
        if resolved_cost is None or str(resolved_cost).strip() == "":
            raise ValueError(
                f"Cannot value stock-sync movement for product {product.name or product.id}: "
                "no unit cost was supplied and the product has no cost price."
            )
        try:
            unit_cost_decimal = Decimal(str(resolved_cost))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError(f"Cannot value stock-sync movement: invalid unit cost {resolved_cost!r}") from None
        if unit_cost_decimal <= 0:
            raise ValueError(
                f"Cannot value stock-sync movement for product {product.name or product.id}: "
                "unit cost must be greater than zero."
            )

        # Chart first, then concept resolution — the same order adjust_stock and
        # add_opening_stock use, because a concept is resolved against the
        # tenant's own chart and mapping.
        GLService.ensure_core_accounts(tenant_id=tenant_id)
        warehouse_id = warehouse.id if warehouse is not None else None

        if qty > 0:
            # Receipt side of the sync: MWAC update + the opening-stock GL shape
            # (Dr Inventory Asset / Cr Opening Balance Equity). There is no
            # supplier invoice behind an inbound sync, so an equity counterpart
            # is the only honest one — inventing an AP line would be a lie.
            StockService._update_wac_on_receipt(
                tenant_id=tenant_id,
                product_id=product.id,
                warehouse_id=warehouse_id,
                received_qty=qty,
                unit_cost_aed=unit_cost_decimal,
                reference_type=GLRef.INVENTORY_MIGRATION,
                reference_id=movement.id,
                movement_type=movement_type,
            )
            if movement_type == "return":
                # Goods coming back from a customer are not new inventory
                # from nowhere: the counterpart is Sales Returns, not opening
                # balance equity. The adjustment GL path already maps that
                # concept for a positive movement (Dr asset / Cr returns).
                StockService._post_adjustment_gl(
                    movement,
                    unit_cost=unit_cost_decimal,
                    reference_type=GLRef.INVENTORY_MIGRATION,
                )
                return movement
            asset_account = GLService.get_account_code_for_concept(
                "INVENTORY_ASSET", tenant_id=tenant_id, branch_id=branch_id
            )
            equity_account = GLService.get_account_code_for_concept(
                "OPENING_BALANCE_EQUITY", tenant_id=tenant_id, branch_id=branch_id
            )
            cost_value = (qty * unit_cost_decimal).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            lines = [
                {
                    "account": asset_account,
                    "concept_code": "INVENTORY_ASSET",
                    "debit": cost_value,
                    "credit": 0,
                    "description": f"{sync_label} - {product.name}",
                    "warehouse_id": movement.warehouse_id,
                },
                {
                    "account": equity_account,
                    "concept_code": "OPENING_BALANCE_EQUITY",
                    "debit": 0,
                    "credit": cost_value,
                    "description": f"{sync_label} - {product.name}",
                    "warehouse_id": movement.warehouse_id,
                },
            ]
            post_or_fail(
                lines=lines,
                description=f"{sync_label} - {product.name}",
                reference_type=GLRef.INVENTORY_MIGRATION,
                reference_id=movement.id,
                branch_id=branch_id,
                tenant_id=tenant_id,
            )
        else:
            # Issue side: unwind the shelf valuation, then post the movement's
            # own counterpart concept (sale -> COGS, return -> Sales Returns,
            # count adjustment -> Adjustment Loss) with exactly the cost used
            # for the unwind.
            StockService._decrement_wac_on_issue(
                tenant_id=tenant_id,
                product_id=product.id,
                warehouse_id=warehouse_id,
                issued_qty=abs(qty),
                unit_cost=unit_cost_decimal,
                movement_type=movement_type,
                reference_type=GLRef.INVENTORY_MIGRATION,
                reference_id=movement.id,
            )
            StockService._post_adjustment_gl(
                movement,
                unit_cost=unit_cost_decimal,
                reference_type=GLRef.INVENTORY_MIGRATION,
            )
        return movement

    @staticmethod
    def _decrement_wac_on_issue(
        tenant_id, product_id, warehouse_id, issued_qty, unit_cost, movement_type, reference_type, reference_id
    ):
        """Mirror ``_update_wac_on_receipt`` for a value-bearing issue.

        Runs inside an existing transaction; locks the PWC row so two concurrent
        issues cannot lose each other's valuation update, and writes the same
        immutable ``ProductCostHistory`` audit row a sale would.
        """
        from datetime import datetime

        query = ProductWarehouseCost.query.filter_by(
            tenant_id=tenant_id, product_id=product_id, warehouse_id=warehouse_id
        )
        pwc = _safe_for_update(query, label=f"PWC(sync issue) p={product_id} w={warehouse_id}")
        if pwc is None:
            old_qty = Decimal("0")
            old_value = Decimal("0")
            old_avg = None
        else:
            old_qty = Decimal(str(pwc.total_quantity or 0))
            old_value = Decimal(str(pwc.total_value or 0))
            old_avg = Decimal(str(pwc.average_cost)) if pwc.average_cost is not None else None
            if not pwc.has_consistent_valuation():
                current_app.logger.warning(
                    "PWC valuation invariant broken before issue p=%s w=%s qty=%s value=%s",
                    product_id,
                    warehouse_id,
                    old_qty,
                    old_value,
                )

        new_qty, new_value, new_avg = StockService._mwac_calc(old_qty, old_value, -abs(issued_qty), unit_cost)
        new_qty, new_value, new_avg = StockService._align_mwac_at_zero(new_qty, new_value, new_avg)
        if pwc is None:
            pwc = ProductWarehouseCost(
                tenant_id=tenant_id,
                product_id=product_id,
                warehouse_id=warehouse_id,
                total_quantity=new_qty,
                total_value=new_value,
                average_cost=new_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            )
            db.session.add(pwc)
        else:
            pwc.total_quantity = new_qty
            pwc.total_value = new_value
            pwc.average_cost = new_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            pwc.last_updated = datetime.now(UTC)

        db.session.add(
            ProductCostHistory(
                tenant_id=tenant_id,
                product_id=product_id,
                warehouse_id=warehouse_id,
                movement_type=movement_type,
                reference_type=reference_type,
                reference_id=reference_id,
                old_average_cost=old_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if old_avg else None,
                new_average_cost=pwc.average_cost,
                quantity_change=-abs(issued_qty),
                old_total_quantity=old_qty,
                new_total_quantity=new_qty,
                old_total_value=old_value,
                new_total_value=new_value,
                movement_unit_cost=unit_cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            )
        )

    @staticmethod
    def create_movement(
        product_id,
        quantity,
        movement_type,
        reference_type=None,
        reference_id=None,
        notes=None,
        warehouse_id=None,
        resolved_product=None,
        resolved_warehouse=None,
    ):
        """Create a stock movement.

        ``resolved_product`` / ``resolved_warehouse`` let a caller that already
        holds these rows (a batch sync, an importer) pass them in instead of making
        this method re-fetch them per row. They are validated the same way as the
        fetched ones, so passing them is a pure optimisation: identity and tenant
        checks still run, and a caller that passes nothing keeps the old behaviour.
        """
        from utils.field_validators import validate_stock_movement_type

        movement_type = validate_stock_movement_type(movement_type)
        qty = Decimal(str(quantity))
        try:
            product = resolved_product if resolved_product is not None else db.session.get(Product, product_id)

            if not product:
                raise ValueError(
                    gettext(f"⚠️ المنتج غير موجود (ID: {product_id}).\n💡 تأكد من اختيار منتج صحيح من القائمة.")
                )

            # One lock order for every stock mutation: the product row first,
            # then its warehouse rows (PWS/PWC). Two movements on different
            # warehouses otherwise race on the denormalized
            # product.current_stock (lost update), and a path that locks a
            # warehouse before the product could deadlock with this one.
            StockService._lock_product(product)

            try:
                user_id = current_user.id if current_user and current_user.is_authenticated else None
            except Exception:
                current_app.logger.debug("Could not resolve current_user.id for stock movement")
                user_id = None

            tenant_id = product.tenant_id if product is not None else None
            assert_caller_tenant(tenant_id)

            # تحديد المستودع
            if warehouse_id:
                warehouse = (
                    resolved_warehouse
                    if resolved_warehouse is not None
                    else Warehouse.query.filter_by(id=warehouse_id, is_active=True).first()
                )
                if not warehouse:
                    raise ValueError(gettext(f"⚠️ المستودع المحدد غير موجود أو غير نشط (ID: {warehouse_id})."))
                if (
                    tenant_id is not None
                    and (warehouse.tenant_id if warehouse is not None else None) is not None
                    and warehouse.tenant_id != tenant_id
                ):
                    raise ValueError(gettext(f"⚠️ المستودع (ID: {warehouse_id}) لا ينتمي لنفس شركة المنتج."))
            else:
                warehouse = resolved_warehouse
                if warehouse is None:
                    warehouse = Warehouse.query.filter_by(tenant_id=tenant_id, is_active=True, is_main=True).first()
                    if not warehouse:
                        warehouse = Warehouse.query.filter_by(tenant_id=tenant_id, is_active=True).first()

                if not warehouse:
                    warehouse = Warehouse(
                        name="Main Warehouse",
                        name_ar=gettext("المستودع الرئيسي"),
                        is_active=True,
                        is_main=True,
                        tenant_id=tenant_id,
                    )
                    db.session.add(warehouse)
                    db.session.flush()

            if (warehouse.tenant_id if warehouse is not None else None) is None and tenant_id is not None:
                warehouse.tenant_id = tenant_id

            movement = StockMovement(
                tenant_id=tenant_id,
                product_id=product_id,
                warehouse_id=warehouse.id,
                movement_type=movement_type,
                quantity=qty,
                reference_type=reference_type,
                reference_id=reference_id,
                user_id=user_id,
                notes=notes,
            )

            db.session.add(movement)

            # Update ProductWarehouseStock (per-warehouse tracking) with row lock
            q_pws = ProductWarehouseStock.query.filter_by(
                tenant_id=tenant_id,
                product_id=product_id,
                warehouse_id=warehouse.id,
            )
            pws = _safe_for_update(q_pws, label=f"PWS p={product_id} w={warehouse.id}")
            if pws:
                new_qty_pws = pws.quantity + qty
                if new_qty_pws < 0 and not warehouse.allow_negative_inventory:
                    log_financial(
                        f"Negative stock blocked (warehouse level) for product #{product_id}",
                        tenant_id=tenant_id,
                        event="negative_stock_blocked",
                        scope="warehouse",
                        product_id=product_id,
                        warehouse_id=warehouse.id,
                        available=str(pws.quantity),
                        requested=str(abs(qty)),
                    )
                    raise ValueError(
                        gettext(
                            f'❌ المخزون غير كافٍ في المستودع للمنتج "{product.name}"!\n'
                            f"📦 المتوفر في المستودع: {pws.quantity} | المطلوب: {abs(qty)}\n"
                            f"💡 قلل الكمية أو انقل مخزوناً من مستودع آخر."
                        )
                    )
                pws.quantity = new_qty_pws
                pws.updated_at = datetime.now(UTC)
            else:
                if qty < 0 and not warehouse.allow_negative_inventory:
                    log_financial(
                        f"Negative stock blocked (warehouse level, no stock row) for product #{product_id}",
                        tenant_id=tenant_id,
                        event="negative_stock_blocked",
                        scope="warehouse",
                        product_id=product_id,
                        warehouse_id=warehouse.id,
                        available="0",
                        requested=str(abs(qty)),
                    )
                    raise ValueError(
                        gettext(
                            f'❌ المخزون غير كافٍ في المستودع للمنتج "{product.name}"!\n'
                            f"📦 المتوفر في المستودع: 0 | المطلوب: {abs(qty)}\n"
                            f"💡 أضف مخزوناً أولاً."
                        )
                    )
                pws = ProductWarehouseStock(
                    tenant_id=tenant_id,
                    product_id=product_id,
                    warehouse_id=warehouse.id,
                    quantity=qty,
                )
                db.session.add(pws)

            # Sync Product.current_stock from PWS aggregate to eliminate drift.
            # This ensures current_stock always reflects the true sum of all
            # per-warehouse quantities, preventing desync.
            StockService._sync_current_stock(product)

            if product.current_stock < 0 and not warehouse.allow_negative_inventory:
                log_financial(
                    f"Negative stock blocked (product level) for product #{product_id}",
                    tenant_id=tenant_id,
                    event="negative_stock_blocked",
                    scope="product",
                    product_id=product_id,
                    warehouse_id=warehouse.id,
                    available=str(product.current_stock),
                    requested=str(quantity),
                )
                raise ValueError(
                    gettext(
                        f'❌ المخزون غير كافٍ للمنتج "{product.name}"!\n📦 المتوفر: {product.current_stock} | المطلوب: {quantity}\n💡 قلل الكمية أو اطلب مخزون جديد من المورد.'
                    )
                )

            try:
                current_app.logger.info(f"Stock movement: {movement_type} {quantity} of product #{product_id}")
            except Exception:
                logger.warning(
                    "Failed to log stock movement info for product #%s",
                    product_id,
                    exc_info=True,
                )

            # Real-time broadcast (best-effort; outer atomic_transaction governs
            # the actual commit so a later rollback may leave subscribers with
            # a stale event — they will receive the corrected event on retry).
            try:
                from services.websocket_service import broadcast_stock_alert

                broadcast_stock_alert(
                    {
                        "product_id": product_id,
                        "warehouse_id": getattr(warehouse, "id", None),
                        "movement_type": movement_type,
                        "quantity": str(qty),
                        "current_stock": str(product.current_stock),
                        "tenant_id": tenant_id,
                    }
                )
            except Exception:
                current_app.logger.debug("Stock alert broadcast failed (best-effort)", exc_info=True)

            return movement

        except Exception as e:
            current_app.logger.error(f"Stock movement failed: {e}")
            raise

    @staticmethod
    def transfer_stock(product_id, from_warehouse_id, to_warehouse_id, quantity, notes=None, user=None):
        """Transfer quantity between warehouses (net zero on product.current_stock)."""
        qty = abs(Decimal(str(quantity)))
        if qty <= 0:
            raise ValueError(gettext("الكمية يجب أن تكون أكبر من صفر."))

        product = db.session.get(Product, product_id)
        if not product:
            raise ValueError(gettext("المنتج غير موجود."))
        # Same global lock order as create_movement: the product row before
        # any warehouse valuation row, so a transfer cannot deadlock with a
        # concurrent sale of the same product.
        StockService._lock_product(product)
        tenant_id = product.tenant_id if product is not None else None
        assert_caller_tenant(tenant_id)

        from_wh = Warehouse.query.filter_by(id=int(from_warehouse_id), is_active=True).first()
        to_wh = Warehouse.query.filter_by(id=int(to_warehouse_id), is_active=True).first()
        if not from_wh or not to_wh:
            raise ValueError(gettext("المستودع المصدر أو الوجهة غير موجود أو غير نشط."))
        if from_wh.id == to_wh.id:
            raise ValueError(gettext("لا يمكن التحويل إلى نفس المستودع."))

        # التحقق من التينانت
        if tenant_id is not None:
            wh_tenant_ids = [
                (from_wh.tenant_id if from_wh is not None else None),
                (to_wh.tenant_id if to_wh is not None else None),
            ]
            if tenant_id not in wh_tenant_ids:
                raise ValueError(gettext("المنتج لا ينتمي إلى نفس المستودع (تعارض في التينانت)."))
            if from_wh.tenant_id != tenant_id or to_wh.tenant_id != tenant_id:
                raise ValueError(gettext("المستودع المصدر والوجهة يجب أن ينتميان لنفس شركة المنتج."))

        # التحقق من صلاحية المستخدم - إذا تم تمرير مستخدم
        if user is not None:
            from utils.auth_helpers import is_global_owner_user

            if not is_global_owner_user(user):
                from utils.branching import get_accessible_warehouse_ids

                accessible = get_accessible_warehouse_ids(user)
                # An empty access list means the actor can reach no warehouse
                # at all. The old ``if accessible`` guard skipped the check in
                # that case and let a branch-scoped user move stock through
                # any warehouse id; fail closed instead.
                if not accessible or (from_wh.id not in accessible or to_wh.id not in accessible):
                    raise ValueError(gettext("ليس لديك صلاحية الوصول لأحد المستودعين."))

        available = StockService.get_product_stock(product_id, warehouse_id=from_wh.id)
        # The pre-check is advisory: the authoritative guard is the locked PWS
        # row inside create_movement below. Respect the same flag here so a
        # warehouse that allows negative inventory is not refused twice.
        if available < qty and not from_wh.allow_negative_inventory:
            raise ValueError(gettext(f"الكمية غير متوفرة في المستودع المصدر (المتوفر: {available})."))

        label = notes or gettext(f"تحويل من {from_wh.name_ar or from_wh.name} إلى {to_wh.name_ar or to_wh.name}")
        # --- PWC valuation transfer (audit fix D-C8) ---
        # Move average cost value from source to destination
        from models import ProductWarehouseCost

        # Snapshots for the two immutable audit rows written once the outbound
        # and inbound movement ids exist (the history is keyed to both legs).
        _pwc_snapshots = None

        # Lock PWC rows in warehouse-id order to serialize concurrent transfers
        # on the same pair (otherwise two Python RMWs lose valuation updates).
        _lock_order = sorted([from_wh.id, to_wh.id])
        _pwcs = {}

        for _wid in _lock_order:
            _q = ProductWarehouseCost.query.filter_by(tenant_id=tenant_id, product_id=product_id, warehouse_id=_wid)
            _pwcs[_wid] = _safe_for_update(_q, label=f"PWC transfer p={product_id} w={_wid}")
        src_pwc = _pwcs[from_wh.id]
        # A positive quantity with a zero average cost is legitimate (free
        # goods, or a previously emptied shelf). The destination still needs a
        # PWC row with the (zero) valuation moved, so gate on quantity only.
        if src_pwc and src_pwc.total_quantity and src_pwc.total_quantity > 0:
            unit_cost = src_pwc.average_cost or Decimal("0")
            transfer_value = (qty * unit_cost).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            _pwc_snapshots = {
                "src_qty": Decimal(str(src_pwc.total_quantity or 0)),
                "src_value": Decimal(str(src_pwc.total_value or 0)),
                "src_avg": Decimal(str(src_pwc.average_cost or 0)),
                "dest_qty": Decimal(str(_pwcs[to_wh.id].total_quantity or 0)) if _pwcs.get(to_wh.id) else Decimal("0"),
                "dest_value": Decimal(str(_pwcs[to_wh.id].total_value or 0)) if _pwcs.get(to_wh.id) else Decimal("0"),
                "dest_avg": (Decimal(str(_pwcs[to_wh.id].average_cost or 0)) if _pwcs.get(to_wh.id) else None),
                "unit_cost": Decimal(str(unit_cost)),
                "transfer_value": transfer_value,
            }
            if not src_pwc.has_consistent_valuation():
                current_app.logger.warning(
                    "PWC valuation invariant broken before transfer p=%s w=%s qty=%s value=%s",
                    product_id,
                    from_wh.id,
                    _pwc_snapshots["src_qty"],
                    _pwc_snapshots["src_value"],
                )
            # Deduct from source
            src_pwc.total_quantity = (src_pwc.total_quantity - qty).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            src_pwc.total_value = (src_pwc.total_value - transfer_value).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
            if src_pwc.total_quantity > 0:
                src_pwc.average_cost = (src_pwc.total_value / src_pwc.total_quantity).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )
            else:
                # Zero units must carry zero value. A phantom 0.001 used to
                # survive here, contaminating the next receipt's MWAC and
                # breaking inventory-to-GL reconciliation.
                src_pwc.average_cost = Decimal("0.0000")
                src_pwc.total_value = Decimal("0")
            # Add to destination
            dest_pwc = _pwcs.get(to_wh.id)
            if not dest_pwc:
                dest_pwc = ProductWarehouseCost(
                    tenant_id=tenant_id,
                    product_id=product_id,
                    warehouse_id=to_wh.id,
                    total_quantity=Decimal("0"),
                    total_value=Decimal("0"),
                    average_cost=Decimal("0"),
                )
                db.session.add(dest_pwc)
                db.session.flush()
                # Register the freshly created valuation row so the cost-history
                # loop below can read its average cost (it would otherwise find
                # None and crash with AttributeError).
                _pwcs[to_wh.id] = dest_pwc
            dest_pwc.total_quantity = (dest_pwc.total_quantity + qty).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            dest_pwc.total_value = (dest_pwc.total_value + transfer_value).quantize(
                Decimal("0.001"), rounding=ROUND_HALF_UP
            )
            dest_pwc.average_cost = (dest_pwc.total_value / dest_pwc.total_quantity).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            db.session.flush()

        out_movement = StockService.create_movement(
            product_id=product_id,
            quantity=-qty,
            movement_type="transfer",
            reference_type=GLRef.STOCK_TRANSFER,
            notes=label,
            warehouse_id=from_wh.id,
        )
        in_movement = StockService.create_movement(
            product_id=product_id,
            quantity=qty,
            movement_type="transfer",
            reference_type=GLRef.STOCK_TRANSFER,
            reference_id=out_movement.id,
            notes=label,
            warehouse_id=to_wh.id,
        )

        # Every valued transfer reclassifies inventory between two warehouse
        # dimensions of the inventory control account. Without that journal the
        # aggregate still ties out but each warehouse's GL bucket is wrong: the
        # source keeps the value the shelf gave up and the destination has none
        # (measured: wh1 GL 960 vs PWC 660, wh2 GL 180 vs PWC 480 after moving
        # 30 units at 10). Across branches the account codes differ too, so the
        # same entry also moves value between branch books.
        if _pwc_snapshots is not None and _pwc_snapshots["transfer_value"] > 0:
            from_branch, to_branch = from_wh.branch_id, to_wh.branch_id
            from services.gl_posting import post_or_fail
            from services.gl_service import GLService

            GLService.ensure_core_accounts(tenant_id=tenant_id)
            to_account = GLService.get_account_code_for_concept(
                "INVENTORY_ASSET", tenant_id=tenant_id, branch_id=to_branch
            )
            from_account = GLService.get_account_code_for_concept(
                "INVENTORY_ASSET", tenant_id=tenant_id, branch_id=from_branch
            )
            value = _pwc_snapshots["transfer_value"]
            post_or_fail(
                lines=[
                    {
                        "account": to_account,
                        "concept_code": "INVENTORY_ASSET",
                        "debit": value,
                        "credit": 0,
                        "description": f"Stock transfer in - {product.name}",
                        "warehouse_id": to_wh.id,
                    },
                    {
                        "account": from_account,
                        "concept_code": "INVENTORY_ASSET",
                        "debit": 0,
                        "credit": value,
                        "description": f"Stock transfer out - {product.name}",
                        "warehouse_id": from_wh.id,
                    },
                ],
                description=f"Stock transfer - {product.name}",
                reference_type=GLRef.STOCK_TRANSFER,
                reference_id=out_movement.id,
                branch_id=None,
                tenant_id=tenant_id,
            )

        # Available serials travel with the units. Serials already issued or
        # sold are not on the shelf, so only the available ones move; a serial
        # tracked product with no registered serials is a no-op.
        try:
            from services.serial_tracking_service import SerialTrackingService

            for serial in SerialTrackingService.get_serials_in_warehouse(
                from_wh.id, status="available", tenant_id=tenant_id
            ):
                SerialTrackingService.transfer_serial(serial.id, from_wh.id, to_wh.id)
        except Exception:
            current_app.logger.debug(
                "Serial tracking unavailable for transfer of product %s", product_id, exc_info=True
            )

        # FEFO lots are warehouse-scoped. Moving the units without moving the
        # lots left the source holding batches it no longer had and the
        # destination with none, so a later sale silently priced COGS from
        # MWAC instead of the lot costs the tenant enabled FEFO for.
        from services.stock_batch_service import StockBatchService

        if StockBatchService.batches_enabled():
            source_lots = StockBatchService._fefo_query(product_id, from_wh.id, tenant_id).all()
            snapshot = [(Decimal(str(lot.quantity)), lot.unit_cost, lot.expiry_date) for lot in source_lots]
            consumed_qty, _consumed_value = StockBatchService.consume_fefo(product_id, from_wh.id, qty, tenant_id)
            if consumed_qty < qty:
                raise ValueError(gettext("الكمية المتوفرة في دفعات المستودع المصدر أقل من كمية التحويل."))
            to_move = qty
            for lot_qty, unit_cost, expiry_date in snapshot:
                if to_move <= 0:
                    break
                take = min(lot_qty, to_move)
                StockBatchService.record_receipt(
                    tenant_id,
                    product_id,
                    to_wh.id,
                    take,
                    unit_cost,
                    reference_type=GLRef.STOCK_TRANSFER,
                    reference_id=out_movement.id,
                    expiry_date=expiry_date,
                )
                to_move -= take

        # One immutable audit row per leg, written last so the two movement
        # ids exist and no later lookup can autoflush them mid-transfer. A
        # single history row cannot answer "what left A and what arrived in B".
        if _pwc_snapshots is not None:
            for warehouse_id, movement, delta, old_qty, old_value, old_avg in (
                (
                    from_wh.id,
                    out_movement,
                    -qty,
                    _pwc_snapshots["src_qty"],
                    _pwc_snapshots["src_value"],
                    _pwc_snapshots["src_avg"],
                ),
                (
                    to_wh.id,
                    in_movement,
                    qty,
                    _pwc_snapshots["dest_qty"],
                    _pwc_snapshots["dest_value"],
                    _pwc_snapshots["dest_avg"],
                ),
            ):
                new_pwc = _pwcs[warehouse_id]
                db.session.add(
                    ProductCostHistory(
                        tenant_id=tenant_id,
                        product_id=product_id,
                        warehouse_id=warehouse_id,
                        movement_type="transfer",
                        movement_id=movement.id,
                        reference_type=GLRef.STOCK_TRANSFER,
                        reference_id=movement.id,
                        old_average_cost=(
                            old_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if old_avg is not None else None
                        ),
                        new_average_cost=new_pwc.average_cost,
                        quantity_change=delta,
                        old_total_quantity=old_qty,
                        new_total_quantity=Decimal(str(new_pwc.total_quantity or 0)),
                        old_total_value=old_value,
                        new_total_value=Decimal(str(new_pwc.total_value or 0)),
                        movement_unit_cost=_pwc_snapshots["unit_cost"].quantize(
                            Decimal("0.0001"), rounding=ROUND_HALF_UP
                        ),
                    )
                )

        return out_movement, in_movement

    @staticmethod
    def _lock_product(product):
        """Serialize every stock mutation of one product on its own row.

        Global lock order: Product -> ProductWarehouseStock -> ProductWarehouseCost.
        The lock blocks (it is not NOWAIT): every writer takes the product
        first, so a movement waits for the other transaction to commit instead
        of failing under contention, and the aggregate it reads afterwards
        already includes the committed change. Product is fetched fresh under
        the lock by the caller's later queries.

        PostgreSQL only: ``FOR NO KEY UPDATE``, not ``FOR UPDATE``. A sale line
        (or any child row) inserted before this lock holds a KEY SHARE lock on
        the product it references; ``FOR UPDATE`` conflicts with KEY SHARE, so
        two concurrent checkouts of the same product deadlock upgrading their
        own keys. ``FOR NO KEY UPDATE`` still excludes every other writer (and
        itself) but is compatible with KEY SHARE, so the writers serialize
        instead of deadlocking. The product's key is never changed here.
        """
        try:
            dialect_name = db.session.get_bind().dialect.name
        except Exception:
            # Unit tests drive this with a stubbed session and no bound engine;
            # they exercise the ORM branch, which is what they mock anyway.
            dialect_name = ""
        product_id = getattr(product, "id", None)
        if dialect_name == "postgresql" and isinstance(product_id, int):
            db.session.execute(
                text("SELECT id FROM products WHERE id = :product_id FOR NO KEY UPDATE"),
                {"product_id": product_id},
            )
            return
        db.session.query(Product).filter(Product.id == product.id).with_for_update().first()

    @staticmethod
    def _sync_current_stock(product):
        """Reconcile Product.current_stock against the PWS aggregate sum.

        Called after every stock mutation to eliminate data drift between
        per-warehouse tracking and the global stock column.

        ``create_movement`` / ``transfer_stock`` hold the Product row lock
        (``lock_row_for_update``) before this runs, so the aggregate read and
        the write below are serialized per product. Without that lock two
        movements on different warehouses each read a sum that cannot see the
        other's uncommitted row and the last writer wins (reproduced: 100 + 5
        + 7 ended at 107 instead of 112).
        """
        from sqlalchemy import func

        total = (
            db.session.query(func.coalesce(func.sum(ProductWarehouseStock.quantity), 0))
            .filter(
                ProductWarehouseStock.product_id == product.id,
                ProductWarehouseStock.tenant_id == product.tenant_id,
            )
            .scalar()
        )
        product.current_stock = Decimal(str(total))

    @staticmethod
    def process_sale_lines(sale, warehouse_id=None):
        """معالجة بيوع مع خصم من مستودع محدد"""
        # استخدام warehouse_id من sale إذا لم يُمرر
        if not warehouse_id and hasattr(sale, "warehouse_id"):
            warehouse_id = sale.warehouse_id

        for line in sale.lines:
            StockService.remove_stock(
                product_id=line.product_id,
                quantity=line.quantity,
                reference_type=GLRef.SALE,
                reference_id=sale.id,
                notes=f"بيع: {sale.sale_number}",
                warehouse_id=warehouse_id,  # ← تمرير المستودع
            )

            # Serial trace: if the product is serial-tracked, the units
            # that left the shelf are recorded against the sale line. A
            # product with no serials registered returns an empty list,
            # and the quantity alone describes what was sold — the same
            # contract the maintenance path uses, so the two ledgers
            # agree on which physical unit went where.
            try:
                from services.serial_tracking_service import SerialTrackingService

                issued = SerialTrackingService.issue_serials(
                    product_id=line.product_id,
                    warehouse_id=warehouse_id,
                    quantity=int(Decimal(str(line.quantity))),
                    tenant_id=sale.tenant_id,
                    reference_type="sale",
                    reference_id=line.id,
                )
                if issued:
                    line.serial_numbers = issued
            except Exception:
                current_app.logger.debug("Serial tracking unavailable for sale line %s", line.id, exc_info=True)

    @staticmethod
    def _resolve_cogs_unit_cost(product_id, warehouse_id, tenant_id, line_cost_price=None):
        """Resolve unit cost for COGS using Odoo-style fallback chain:
        1. ProductWarehouseCost.average_cost (if stock > 0)
        2. SaleLine.cost_price
        3. Last purchase price from ProductCostHistory
        4. Raise error if all fail — never silently post COGS=0.
        """
        pwc = ProductWarehouseCost.query.filter_by(
            tenant_id=tenant_id,
            product_id=product_id,
            warehouse_id=warehouse_id,
        ).first()
        if pwc and pwc.total_quantity > 0 and pwc.average_cost and pwc.average_cost > Decimal("0"):
            return pwc.average_cost, "mwac"
        if line_cost_price:
            cost = Decimal(str(line_cost_price))
            if cost > Decimal("0"):
                return cost, "cost_price"
        last_purchase = (
            ProductCostHistory.query.filter_by(
                tenant_id=tenant_id,
                product_id=product_id,
                warehouse_id=warehouse_id,
                movement_type="purchase",
            )
            .order_by(ProductCostHistory.created_at.desc())
            .first()
        )
        if last_purchase and last_purchase.movement_unit_cost and last_purchase.movement_unit_cost > Decimal("0"):
            return Decimal(str(last_purchase.movement_unit_cost)), "last_purchase"
        raise ValueError(
            gettext(
                f"لا يمكن تحديد تكلفة البضاعة المباعة (COGS) للمنتج {product_id}: "
                "لا يوجد مخزون، ولا سعر تكلفة، ولا سجل شراء سابق. "
                "يرجى إدخال تكلفة المنتج أو توريد مخزون قبل البيع."
            )
        )

    @staticmethod
    def calculate_sale_cogs_and_deduct(sale, warehouse_id=None):
        """
        Compute COGS using MWAC, deduct stock, update PWC, create audit trail.
        Returns total COGS in AED (Decimal).
        Falls back to SaleLine.cost_price when ENABLE_MWAC is False.
        Never silently posts COGS=0 — raises error if cost cannot be resolved.

        Negative inventory support:
        - If warehouse allows negative inventory, COGS is calculated using the best
          available cost (MWAC, last purchase, or cost_price) and PWC is updated
          even if quantity goes negative. This preserves the cost for future
          retrospective adjustment when the purchase arrives.
        """
        from datetime import datetime

        if not warehouse_id and hasattr(sale, "warehouse_id"):
            warehouse_id = sale.warehouse_id

        tenant_id = sale.tenant_id if sale is not None else None
        mwac_enabled = current_app.config.get("ENABLE_MWAC", False)
        total_cogs = Decimal("0")

        # Determine if negative inventory is allowed for this warehouse
        warehouse = db.session.get(Warehouse, warehouse_id) if warehouse_id else None
        allow_negative = getattr(warehouse, "allow_negative_inventory", False) if warehouse else False

        for line in sale.lines:
            qty = Decimal(str(line.quantity))

            pwc = None
            if mwac_enabled and tenant_id and warehouse_id:
                query = ProductWarehouseCost.query.filter_by(
                    tenant_id=tenant_id,
                    product_id=line.product_id,
                    warehouse_id=warehouse_id,
                )
                pwc = _safe_for_update(query, label=f"PWC p={line.product_id} w={warehouse_id}")

            if pwc and pwc.total_quantity > 0:
                # Normal positive-stock case
                avg_cost = Decimal(str(pwc.average_cost)) if pwc.average_cost is not None else Decimal("0")
                movement_cost = avg_cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                if tenant_id and warehouse_id and StockBatchService.batches_enabled():
                    consumed_qty, consumed_value = StockBatchService.consume_fefo(
                        product_id=line.product_id,
                        warehouse_id=warehouse_id,
                        quantity=qty,
                        tenant_id=tenant_id,
                    )
                    if consumed_qty > 0:
                        remainder_value = avg_cost * (qty - consumed_qty)
                        movement_cost = ((consumed_value + remainder_value) / qty).quantize(
                            Decimal("0.0001"), rounding=ROUND_HALF_UP
                        )
                cogs = (movement_cost * qty).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                old_qty = Decimal(str(pwc.total_quantity)) if pwc.total_quantity is not None else Decimal("0")
                old_value = Decimal(str(pwc.total_value)) if pwc.total_value is not None else Decimal("0")
                old_avg = avg_cost
                new_qty, new_value, new_avg = StockService._mwac_calc(old_qty, old_value, -qty, movement_cost)
                pwc.total_quantity = new_qty
                pwc.total_value = new_value
                pwc.average_cost = new_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                pwc.last_updated = datetime.now(UTC)
                pch = ProductCostHistory(
                    tenant_id=tenant_id,
                    product_id=line.product_id,
                    warehouse_id=warehouse_id,
                    movement_type="sale",
                    reference_type=GLRef.SALE,
                    reference_id=sale.id,
                    old_average_cost=old_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
                    new_average_cost=pwc.average_cost,
                    quantity_change=-qty,
                    old_total_quantity=old_qty,
                    new_total_quantity=new_qty,
                    old_total_value=old_value,
                    new_total_value=new_value,
                    movement_unit_cost=movement_cost,
                )
                db.session.add(pch)
            elif allow_negative:
                avg_cost, source = StockService._resolve_cogs_unit_cost(
                    line.product_id,
                    warehouse_id,
                    tenant_id,
                    line_cost_price=line.cost_price,
                )
                cogs = (avg_cost * qty).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                current_app.logger.warning(
                    "Negative inventory sale (%s) for product %s sale %s: unit_cost=%s, qty=%s",
                    source,
                    line.product_id,
                    sale.sale_number,
                    avg_cost,
                    qty,
                )

                if pwc:
                    old_qty = Decimal(str(pwc.total_quantity)) if pwc.total_quantity is not None else Decimal("0")
                    old_value = Decimal(str(pwc.total_value)) if pwc.total_value is not None else Decimal("0")
                    old_avg = Decimal(str(pwc.average_cost)) if pwc.average_cost is not None else Decimal("0")
                    new_qty, new_value, new_avg = StockService._mwac_calc(
                        old_qty, old_value, -qty, avg_cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                    )
                    pwc.total_quantity = new_qty
                    pwc.total_value = new_value
                    pwc.average_cost = new_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                    pwc.last_updated = datetime.now(UTC)
                else:
                    # Create PWC with negative quantity (first negative sale for this product+warehouse)
                    old_qty = Decimal("0")
                    old_value = Decimal("0")
                    old_avg = None
                    new_qty = -qty
                    new_value = -(qty * avg_cost)
                    new_avg = avg_cost

                    pwc = ProductWarehouseCost(
                        tenant_id=tenant_id,
                        product_id=line.product_id,
                        warehouse_id=warehouse_id,
                        total_quantity=new_qty,
                        total_value=new_value,
                        average_cost=new_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
                    )
                    db.session.add(pwc)

                pch = ProductCostHistory(
                    tenant_id=tenant_id,
                    product_id=line.product_id,
                    warehouse_id=warehouse_id,
                    movement_type="sale",
                    reference_type=GLRef.SALE,
                    reference_id=sale.id,
                    old_average_cost=(
                        old_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if old_avg is not None else None
                    ),
                    new_average_cost=pwc.average_cost,
                    quantity_change=-qty,
                    old_total_quantity=old_qty,
                    new_total_quantity=new_qty,
                    old_total_value=old_value,
                    new_total_value=new_value,
                    movement_unit_cost=avg_cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
                )
                db.session.add(pch)
            else:
                avg_cost, source = StockService._resolve_cogs_unit_cost(
                    line.product_id,
                    warehouse_id,
                    tenant_id,
                    line_cost_price=line.cost_price,
                )
                cogs = (avg_cost * qty).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                current_app.logger.warning(
                    "COGS resolved via fallback (%s) for product %s sale %s: unit_cost=%s",
                    source,
                    line.product_id,
                    sale.sale_number,
                    avg_cost,
                )

            total_cogs += cogs

        return total_cogs.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    @staticmethod
    def process_purchase_lines(purchase, warehouse_id=None):
        if not warehouse_id and hasattr(purchase, "warehouse_id"):
            warehouse_id = purchase.warehouse_id

        tenant_id = purchase.tenant_id if purchase is not None else None
        mwac_enabled = current_app.config.get("ENABLE_MWAC", False)
        processed_product_ids = set()

        for line in purchase.lines:
            StockService.add_stock(
                product_id=line.product_id,
                quantity=line.quantity,
                reference_type=GLRef.PURCHASE,
                reference_id=purchase.id,
                notes=gettext(f"شراء: {purchase.purchase_number}"),
                warehouse_id=warehouse_id,
            )

            product = db.session.get(Product, line.product_id)
            if not product:
                continue
            processed_product_ids.add(product.id)

            capitalize_landed = current_app.config.get("ENABLE_LANDED_COST_CAPITALIZATION", True)
            unit_cost_for_valuation = line.landed_inventory_unit_cost if capitalize_landed else line.inventory_unit_cost
            # D23: Landed costs (freight/insurance/customs/other) are stored in purchase.currency,
            # so landed_inventory_unit_cost is wholly in purchase currency. A single FX
            # conversion converts the full landed cost to base currency. If landed costs
            # were ever collected in a different currency, introduce
            # purchase.landed_cost_currency and convert that slice separately to avoid
            # double conversion.
            exchange_rate_decimal = Decimal(str(purchase.exchange_rate)) if purchase.exchange_rate else Decimal("1")
            if exchange_rate_decimal <= Decimal("0"):
                exchange_rate_decimal = Decimal("1")
            from utils.currency_utils import convert_and_quantize_aed

            cost_in_aed = convert_and_quantize_aed(
                unit_cost_for_valuation,
                purchase.currency,
                exchange_rate_decimal,
                base_currency=getattr(purchase, "base_currency", None),
                tenant_id=tenant_id,
            )

            # MWAC recalculation (Phase 4)
            if mwac_enabled and tenant_id and warehouse_id:
                StockService._update_wac_on_receipt(
                    tenant_id=tenant_id,
                    product_id=line.product_id,
                    warehouse_id=warehouse_id,
                    received_qty=Decimal(str(line.quantity)),
                    unit_cost_aed=cost_in_aed,
                    reference_type=GLRef.PURCHASE,
                    reference_id=purchase.id,
                )

        # Recalculate global product.cost_price as weighted average across all warehouses
        # to prevent a single warehouse receipt from corrupting the global cost
        for pid in processed_product_ids:
            product = db.session.get(Product, pid)
            if not product:
                continue
            pwc_list = ProductWarehouseCost.query.filter_by(
                tenant_id=tenant_id,
                product_id=pid,
            ).all()
            total_val = Decimal("0")
            total_qty = Decimal("0")
            for pwc in pwc_list:
                total_val += Decimal(str(pwc.total_value or 0))
                total_qty += Decimal(str(pwc.total_quantity or 0))
            if total_qty > 0:
                product.cost_price = (total_val / total_qty).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            else:
                product.cost_price = Decimal("0")

    @staticmethod
    def _post_retrospective_cost_adjustment(
        tenant_id,
        product_id,
        warehouse_id,
        old_qty,
        old_avg,
        unit_cost_aed,
        received_qty,
        reference_type,
        reference_id,
    ):
        """
        Post a GL adjustment when a purchase is received for a product that had negative stock.
        The accumulated cost difference (between the fallback cost used for negative sales
        and the actual new purchase cost) is posted to the inventory adjustment account.
        """
        from services.gl_posting import post_or_fail
        from services.gl_service import GLService

        # Only adjust if there was negative stock before this purchase
        if old_qty >= 0:
            return Decimal("0")

        if old_avg is None or old_avg <= 0:
            return Decimal("0")

        if unit_cost_aed is None or unit_cost_aed <= 0:
            return Decimal("0")

        negative_qty = abs(old_qty)
        # Variance = negative_qty * (new_cost - old_avg)
        variance = (negative_qty * (unit_cost_aed - old_avg)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if abs(variance) <= Decimal("0.001"):
            return Decimal("0")

        product = db.session.get(Product, product_id)
        warehouse = db.session.get(Warehouse, warehouse_id) if warehouse_id else None
        branch_id = warehouse.branch_id if warehouse else None
        product_name = product.name if product else f"Product #{product_id}"

        GLService.ensure_core_accounts(tenant_id=tenant_id)
        asset_account = GLService.get_account_code_for_concept(
            "INVENTORY_ASSET", tenant_id=tenant_id, branch_id=branch_id
        )

        if variance > 0:
            # New cost > old average: inventory value needs to be reduced (loss)
            loss_account = GLService.get_account_code_for_concept(
                "INVENTORY_ADJUSTMENT_LOSS", tenant_id=tenant_id, branch_id=branch_id
            )
            lines = [
                {
                    "account": loss_account,
                    "concept_code": "INVENTORY_ADJUSTMENT_LOSS",
                    "debit": variance,
                    "credit": 0,
                    "description": f"Retrospective cost adjustment (negative stock) - {product_name}",
                },
                {
                    "account": asset_account,
                    "concept_code": "INVENTORY_ASSET",
                    "debit": 0,
                    "credit": variance,
                    "description": f"Retrospective cost adjustment (negative stock) - {product_name}",
                },
            ]
            description = f"Retrospective Cost Adjustment (Loss) — {product_name}"
        else:
            # New cost < old average: inventory value needs to be increased (gain)
            gain_account = GLService.get_account_code_for_concept(
                "INVENTORY_ADJUSTMENT_GAIN", tenant_id=tenant_id, branch_id=branch_id
            )
            lines = [
                {
                    "account": asset_account,
                    "concept_code": "INVENTORY_ASSET",
                    "debit": abs(variance),
                    "credit": 0,
                    "description": f"Retrospective cost adjustment (negative stock) - {product_name}",
                },
                {
                    "account": gain_account,
                    "concept_code": "INVENTORY_ADJUSTMENT_GAIN",
                    "debit": 0,
                    "credit": abs(variance),
                    "description": f"Retrospective cost adjustment (negative stock) - {product_name}",
                },
            ]
            description = f"Retrospective Cost Adjustment (Gain) — {product_name}"

        # Fail loud. post_or_fail exists to be loud - it raises GlPostingError on
        # any failure, including the fail-fast GLMappingError that
        # _resolve_gl_concept_account raises on dynamic-mapping failure, which
        # is the most likely error to occur here.
        #
        # This used to catch Exception, log a warning, and then return `variance`
        # as though it had posted. The caller at :1042 ignores the return value,
        # so the log line was the only signal, and the receiving transaction
        # committed regardless: the receipt and its ProductWarehouseCost update
        # went through while account 1140 was never credited and 5150 never
        # debited. The inventory sub-ledger and the GL control account then
        # diverged by `variance` permanently, with no field anywhere recording
        # that the post had failed, and it repeated on every negative-stock
        # receipt.
        #
        # Raising rolls the enclosing atomic_transaction back, so a movement is
        # never committed with its GL side missing. That is the same contract
        # every other post_or_fail caller in the codebase already honours.
        post_or_fail(
            lines=lines,
            description=description,
            reference_type=reference_type,
            reference_id=reference_id,
            branch_id=branch_id,
            tenant_id=tenant_id,
        )
        current_app.logger.info(
            "Retrospective cost adjustment posted for product %s, warehouse %s: variance=%s",
            product_id,
            warehouse_id,
            variance,
        )

        return variance

    @staticmethod
    def _update_wac_on_receipt(
        tenant_id,
        product_id,
        warehouse_id,
        received_qty,
        unit_cost_aed,
        reference_type,
        reference_id,
        movement_type="purchase",
    ):
        """Recalculate MWAC when stock is received. Must run inside an existing transaction."""
        from datetime import datetime

        query = ProductWarehouseCost.query.filter_by(
            tenant_id=tenant_id,
            product_id=product_id,
            warehouse_id=warehouse_id,
        )
        pwc = _safe_for_update(query, label=f"PWC(receipt) p={product_id} w={warehouse_id}")

        if pwc:
            old_qty = pwc.total_quantity
            old_value = pwc.total_value
            old_avg = Decimal(str(pwc.average_cost)) if pwc.average_cost is not None else Decimal("0")
            if not pwc.has_consistent_valuation():
                current_app.logger.warning(
                    "PWC valuation invariant broken before receipt p=%s w=%s qty=%s value=%s",
                    product_id,
                    warehouse_id,
                    old_qty,
                    old_value,
                )
            new_qty, new_value, new_avg = StockService._mwac_calc(old_qty, old_value, received_qty, unit_cost_aed)
            new_qty, new_value, new_avg = StockService._align_mwac_at_zero(new_qty, new_value, new_avg)

            pwc.total_quantity = new_qty
            pwc.total_value = new_value
            pwc.average_cost = new_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            pwc.last_updated = datetime.now(UTC)

            # Retrospective cost adjustment for negative stock
            had_negative_stock = old_qty < 0
            had_positive_avg = old_avg > 0
            if had_negative_stock and had_positive_avg:
                StockService._post_retrospective_cost_adjustment(
                    tenant_id=tenant_id,
                    product_id=product_id,
                    warehouse_id=warehouse_id,
                    old_qty=old_qty,
                    old_avg=old_avg,
                    unit_cost_aed=unit_cost_aed,
                    received_qty=received_qty,
                    reference_type=reference_type,
                    reference_id=reference_id,
                )
        else:
            # First receipt for this product+warehouse
            old_qty = Decimal("0")
            old_value = Decimal("0")
            old_avg = None
            new_qty = received_qty
            new_value = received_qty * unit_cost_aed
            new_avg = unit_cost_aed

            pwc = ProductWarehouseCost(
                tenant_id=tenant_id,
                product_id=product_id,
                warehouse_id=warehouse_id,
                total_quantity=new_qty,
                total_value=new_value,
                average_cost=new_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            )
            db.session.add(pwc)

        # Immutable audit trail
        pch = ProductCostHistory(
            tenant_id=tenant_id,
            product_id=product_id,
            warehouse_id=warehouse_id,
            movement_type=movement_type,
            reference_type=reference_type,
            reference_id=reference_id,
            old_average_cost=(
                old_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if old_avg is not None else None
            ),
            new_average_cost=pwc.average_cost,
            quantity_change=received_qty,
            old_total_quantity=old_qty,
            new_total_quantity=new_qty,
            old_total_value=old_value,
            new_total_value=new_value,
            movement_unit_cost=unit_cost_aed.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
        )
        db.session.add(pch)

        if StockBatchService.batches_enabled():
            StockBatchService.record_receipt(
                tenant_id=tenant_id,
                product_id=product_id,
                warehouse_id=warehouse_id,
                quantity=received_qty,
                unit_cost=unit_cost_aed,
                reference_type=reference_type,
                reference_id=reference_id,
            )

    @staticmethod
    def reverse_sale(sale):
        """إلغاء بيع - إرجاع للمستودع الأصلي مع عكس MWAC"""
        from datetime import datetime

        warehouse_id = getattr(sale, "warehouse_id", None)
        tenant_id = sale.tenant_id if sale is not None else None
        mwac_enabled = current_app.config.get("ENABLE_MWAC", False)

        for line in sale.lines:
            StockService.add_stock(
                product_id=line.product_id,
                quantity=line.quantity,
                reference_type=GLRef.SALE_REVERSED,
                reference_id=sale.id,
                notes=gettext(f"إلغاء بيع: {sale.sale_number}"),
                warehouse_id=warehouse_id,
            )

            # The goods came back to the shelf, so their serials must be
            # available again. A sale marks a serial ``sold`` (a maintenance
            # job marks it ``issued``); restore_serials handles both and clears
            # both FK columns so no stale sale line owns the unit.
            serial_numbers = getattr(line, "serial_numbers", None)
            if isinstance(serial_numbers, str):
                import json

                try:
                    serial_numbers = json.loads(serial_numbers)
                except (TypeError, ValueError):
                    serial_numbers = [serial_numbers]
            if isinstance(serial_numbers, (list, tuple)) and serial_numbers:
                try:
                    from services.serial_tracking_service import SerialTrackingService

                    SerialTrackingService.restore_serials(list(serial_numbers), tenant_id=tenant_id)
                except Exception:
                    current_app.logger.debug("Serial restore unavailable for reversed sale %s", sale.id, exc_info=True)

            # عكس MWAC إذا كان مفعلاً
            if mwac_enabled and tenant_id and warehouse_id:
                q_rev = ProductWarehouseCost.query.filter_by(
                    tenant_id=tenant_id,
                    product_id=line.product_id,
                    warehouse_id=warehouse_id,
                )
                pwc = _safe_for_update(
                    q_rev,
                    label=f"PWC(reverse_sale) p={line.product_id} w={warehouse_id}",
                )

                if pwc:
                    # البحث عن سجل التكلفة الأصلي للبيع لاستخدام قيمة COGS الأصلية
                    cost_history = (
                        ProductCostHistory.query.filter_by(
                            tenant_id=tenant_id,
                            product_id=line.product_id,
                            warehouse_id=warehouse_id,
                            movement_type="sale",
                            reference_type=GLRef.SALE,
                            reference_id=sale.id,
                        )
                        .order_by(ProductCostHistory.id.desc())
                        .first()
                    )

                    qty = Decimal(str(line.quantity))
                    if cost_history:
                        # استخدام قيم COGS الأصلية من سجل التكلفة
                        original_cogs = abs(Decimal(str(cost_history.movement_unit_cost)) * qty)
                    else:
                        original_cogs = pwc.average_cost * qty if pwc.average_cost else Decimal("0")

                    old_qty = pwc.total_quantity
                    old_value = pwc.total_value
                    old_avg = Decimal(str(pwc.average_cost)) if pwc.average_cost is not None else Decimal("0")
                    new_qty, new_value, new_avg = StockService._mwac_calc(
                        old_qty,
                        old_value,
                        qty,
                        (
                            (original_cogs / qty).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                            if qty > 0
                            else Decimal("0")
                        ),
                    )

                    pwc.total_quantity = new_qty
                    pwc.total_value = new_value
                    pwc.average_cost = new_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                    pwc.last_updated = datetime.now(UTC)

                    # سجل تدقيق عكس التكلفة
                    pch = ProductCostHistory(
                        tenant_id=tenant_id,
                        product_id=line.product_id,
                        warehouse_id=warehouse_id,
                        movement_type="sale_reversal",
                        reference_type=GLRef.SALE_REVERSED,
                        reference_id=sale.id,
                        old_average_cost=(
                            old_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if old_avg else None
                        ),
                        new_average_cost=pwc.average_cost,
                        quantity_change=qty,
                        old_total_quantity=old_qty,
                        new_total_quantity=new_qty,
                        old_total_value=old_value,
                        new_total_value=new_value,
                        movement_unit_cost=(
                            (original_cogs / qty).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                            if qty > 0
                            else Decimal("0")
                        ),
                    )
                    db.session.add(pch)

                    if StockBatchService.batches_enabled():
                        StockBatchService.restore_on_reversal(
                            tenant_id=tenant_id,
                            product_id=line.product_id,
                            warehouse_id=warehouse_id,
                            quantity=qty,
                            unit_cost=(original_cogs / qty) if qty > 0 else Decimal("0"),
                            reference_id=sale.id,
                        )

    @staticmethod
    def reverse_purchase(purchase):
        """إلغاء شراء - حذف المخزون مع عكس MWAC واستخدام التكلفة الأصلية من سجل التدقيق"""
        from datetime import datetime

        warehouse_id = getattr(purchase, "warehouse_id", None)
        tenant_id = purchase.tenant_id if purchase is not None else None
        mwac_enabled = current_app.config.get("ENABLE_MWAC", False)

        for line in purchase.lines:
            StockService.remove_stock(
                product_id=line.product_id,
                quantity=line.quantity,
                reference_type=GLRef.PURCHASE,
                reference_id=purchase.id,
                notes=gettext(f"إلغاء شراء: {purchase.purchase_number}"),
                warehouse_id=warehouse_id,
            )

            if mwac_enabled and tenant_id and warehouse_id:
                q_rev_pur = ProductWarehouseCost.query.filter_by(
                    tenant_id=tenant_id,
                    product_id=line.product_id,
                    warehouse_id=warehouse_id,
                )
                pwc = _safe_for_update(
                    q_rev_pur,
                    label=f"PWC(reverse_purchase) p={line.product_id} w={warehouse_id}",
                )

                if pwc:
                    cost_history = (
                        ProductCostHistory.query.filter_by(
                            tenant_id=tenant_id,
                            product_id=line.product_id,
                            warehouse_id=warehouse_id,
                            movement_type="purchase",
                            reference_type=GLRef.PURCHASE,
                            reference_id=purchase.id,
                        )
                        .order_by(ProductCostHistory.id.desc())
                        .first()
                    )

                    qty = Decimal(str(line.quantity))

                    if cost_history:
                        original_unit_cost = abs(Decimal(str(cost_history.movement_unit_cost)))
                    else:
                        original_unit_cost = pwc.average_cost if pwc.average_cost else Decimal("0")

                    old_qty = pwc.total_quantity
                    old_value = pwc.total_value
                    old_avg = Decimal(str(pwc.average_cost)) if pwc.average_cost is not None else Decimal("0")
                    new_qty, new_value, new_avg = StockService._mwac_calc(old_qty, old_value, -qty, original_unit_cost)

                    # Preserve the MWAC cost even when the reversal drives stock
                    # to zero/negative so subsequent purchases can apply the
                    # retrospective cost adjustment. Zeroing average_cost here
                    # destroyed cost history for later transactions (H01).
                    pwc.total_quantity = new_qty
                    pwc.total_value = new_value
                    pwc.average_cost = (
                        new_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                        if new_qty > 0
                        else (original_unit_cost or new_avg).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                    )
                    pwc.last_updated = datetime.now(UTC)

                    pch = ProductCostHistory(
                        tenant_id=tenant_id,
                        product_id=line.product_id,
                        warehouse_id=warehouse_id,
                        movement_type="purchase_reversal",
                        reference_type=GLRef.PURCHASE,
                        reference_id=purchase.id,
                        old_average_cost=(
                            old_avg.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if old_avg else None
                        ),
                        new_average_cost=pwc.average_cost,
                        quantity_change=-qty,
                        old_total_quantity=old_qty,
                        new_total_quantity=pwc.total_quantity,
                        old_total_value=old_value,
                        new_total_value=pwc.total_value,
                        movement_unit_cost=original_unit_cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
                    )
                    db.session.add(pch)

    @staticmethod
    def check_availability(product_id, quantity):
        product = db.session.get(Product, product_id)

        if not product:
            return False, gettext("المنتج غير موجود")

        if not product.is_active:
            return False, gettext("المنتج غير نشط")

        if product.current_stock < Decimal(str(quantity)):
            return False, gettext(f"المخزون غير كافٍ (المتوفر: {product.current_stock})")

        return True, gettext("متوفر")

    @staticmethod
    def check_availability_in_warehouse(product_id, quantity, warehouse_id):
        product = db.session.get(Product, product_id)

        if not product:
            return False, gettext("المنتج غير موجود")

        if not product.is_active:
            return False, gettext("المنتج غير نشط")

        warehouse = Warehouse.query.filter_by(id=warehouse_id, is_active=True).first()
        if not warehouse:
            return False, gettext("المستودع غير موجود أو غير نشط")

        if warehouse.allow_negative_inventory:
            return True, gettext("متوفر (البيع بالسالب مفعل)")

        available_qty = StockService.get_product_stock(product_id, warehouse_id=warehouse_id)
        if available_qty < Decimal(str(quantity)):
            return (
                False,
                gettext(f"المخزون غير كافٍ في المستودع المحدد (المتوفر: {available_qty})"),
            )

        return True, "متوفر"

    @staticmethod
    def get_product_stock(product_id, warehouse_id=None, warehouse_ids=None, user=None):
        if warehouse_id is not None:
            warehouse_ids = [warehouse_id]
        elif warehouse_ids is None:
            warehouse_ids = get_accessible_warehouse_ids(user)

        stock_map = get_branch_stock_map(product_ids=[product_id], warehouse_ids=warehouse_ids)
        return stock_map.get(product_id, Decimal("0"))

    @staticmethod
    def get_visible_products_query(user=None):
        from utils.branching import get_visible_products_query

        return get_visible_products_query(user)

    @staticmethod
    def get_low_stock_products(limit=None, user=None):
        branch_warehouse_ids = get_accessible_warehouse_ids(user)
        query = StockService.get_visible_products_query(user).order_by(Product.name)

        if not branch_warehouse_ids and user is not None:
            return []

        products = query.all()
        if branch_warehouse_ids:
            stock_map = get_branch_stock_map(
                product_ids=[product.id for product in products],
                warehouse_ids=branch_warehouse_ids,
            )
            products = [
                product
                for product in products
                if stock_map.get(product.id, Decimal("0")) <= (product.min_stock_alert or Decimal("0"))
            ]
        else:
            products = [
                product
                for product in products
                if (product.current_stock or Decimal("0")) <= (product.min_stock_alert or Decimal("0"))
            ]

        if limit:
            products = products[:limit]

        return products

    @staticmethod
    def get_out_of_stock_products(user=None):
        branch_warehouse_ids = get_accessible_warehouse_ids(user)
        query = StockService.get_visible_products_query(user).order_by(Product.name)

        if not branch_warehouse_ids and user is not None:
            return []

        products = query.all()
        if branch_warehouse_ids:
            stock_map = get_branch_stock_map(
                product_ids=[product.id for product in products],
                warehouse_ids=branch_warehouse_ids,
            )
            return [product for product in products if stock_map.get(product.id, Decimal("0")) <= 0]

        return [product for product in products if (product.current_stock or Decimal("0")) <= 0]

    @staticmethod
    def reconcile_stock(tenant_id=None, commit=False):
        """Sync ProductWarehouseStock with aggregated StockMovement data
        and update Product.current_stock from PWS sums.
        Returns dict with reconciliation stats."""
        from datetime import datetime

        from sqlalchemy import func

        query = db.session.query(
            ProductWarehouseStock.tenant_id,
            ProductWarehouseStock.product_id,
            ProductWarehouseStock.warehouse_id,
        )
        if tenant_id:
            query = query.filter(ProductWarehouseStock.tenant_id == tenant_id)

        movement_totals = db.session.query(
            StockMovement.product_id,
            StockMovement.warehouse_id,
            func.sum(StockMovement.quantity).label("total_qty"),
        )
        if tenant_id:
            movement_totals = movement_totals.filter(StockMovement.tenant_id == tenant_id)
        movement_totals = movement_totals.group_by(StockMovement.product_id, StockMovement.warehouse_id).all()

        now = datetime.now(UTC)
        created = 0
        updated = 0
        errors = 0

        mov_map = {}
        for row in movement_totals:
            key = (row.product_id, row.warehouse_id)
            mov_map[key] = Decimal(str(row.total_qty))

        existing = query.all()
        existing_keys = set()
        for row in existing:
            key = (row.product_id, row.warehouse_id)
            existing_keys.add(key)
            move_qty = mov_map.get(key, Decimal("0"))
            pws = ProductWarehouseStock.query.filter_by(
                tenant_id=row.tenant_id,
                product_id=row.product_id,
                warehouse_id=row.warehouse_id,
            ).first()
            if pws and pws.quantity != move_qty:
                pws.quantity = move_qty
                pws.updated_at = now
                updated += 1

        for (pid, wid), move_qty in mov_map.items():
            if (pid, wid) not in existing_keys:
                warehouse = db.session.get(Warehouse, wid)
                if warehouse:
                    tid = warehouse.tenant_id if tenant_id is None else tenant_id
                    pws = ProductWarehouseStock(
                        tenant_id=tid,
                        product_id=pid,
                        warehouse_id=wid,
                        quantity=move_qty,
                    )
                    db.session.add(pws)
                    created += 1

        all_pws = db.session.query(
            ProductWarehouseStock.product_id,
            func.sum(ProductWarehouseStock.quantity).label("total"),
        )
        if tenant_id:
            all_pws = all_pws.filter(ProductWarehouseStock.tenant_id == tenant_id)
        all_pws = all_pws.group_by(ProductWarehouseStock.product_id).all()

        prod_ids = [r.product_id for r in all_pws]
        products = Product.query.filter(Product.id.in_(prod_ids)).all() if prod_ids else []
        prod_map = {p.id: p for p in products}
        for row in all_pws:
            prod = prod_map.get(row.product_id)
            if prod:
                pws_sum = Decimal(str(row.total))
                if prod.current_stock != pws_sum:
                    prod.current_stock = pws_sum
                    updated += 1

        if commit:
            try:
                db.session.flush()
            except Exception:
                current_app.logger.error("Stock reconcile flush failed", exc_info=True)
                errors += 1
        else:
            db.session.flush()

        return {
            "created": created,
            "updated": updated,
            "errors": errors,
            "total_pws": len(existing) + created,
        }

    @staticmethod
    def get_movement_running_balances(movements, tenant_id=None):
        """Compute display-only running before/after quantities for a page of movements.

        ``StockMovement.quantity`` is signed (see ``reconcile_stock``), so the
        running balance of a ``(product_id, warehouse_id)`` pair is the
        cumulative ``SUM(quantity)`` ordered by ``(created_at ASC, id ASC)``.
        The window spans the pair's FULL tenant history — not just the given
        page — and the result is then narrowed to the page movement ids.

        Args:
            movements: page of ``StockMovement`` rows (any order, any subset).
            tenant_id: optional tenant filter for hard isolation.

        Returns:
            ``{movement_id: (before_qty, after_qty)}`` with ``Decimal`` values,
            where ``before_qty = after_qty - movement.quantity``.

        Read-only helper: performs a single set-based SELECT; no writes, no
        schema changes, no cost/GL side effects.
        """
        from sqlalchemy import func, tuple_

        items = [m for m in (movements or []) if m is not None]
        if not items:
            return {}

        pairs = {(m.product_id, m.warehouse_id) for m in items}
        page_ids = [m.id for m in items]

        after_qty_col = (
            func.sum(StockMovement.quantity)
            .over(
                partition_by=(StockMovement.product_id, StockMovement.warehouse_id),
                order_by=(StockMovement.created_at.asc(), StockMovement.id.asc()),
            )
            .label("after_qty")
        )

        history = db.session.query(
            StockMovement.id.label("id"),
            StockMovement.quantity.label("quantity"),
            after_qty_col,
        )
        if tenant_id is not None:
            history = history.filter(StockMovement.tenant_id == tenant_id)
        history = history.filter(tuple_(StockMovement.product_id, StockMovement.warehouse_id).in_(pairs)).subquery()

        rows = (
            db.session.query(history.c.id, history.c.quantity, history.c.after_qty)
            .filter(history.c.id.in_(page_ids))
            .all()
        )

        balances = {}
        for row in rows:
            after_qty = Decimal(str(row.after_qty or 0))
            qty = Decimal(str(row.quantity or 0))
            balances[row.id] = (after_qty - qty, after_qty)
        return balances

    # ─── Route-facing scoped fetches / listings ───

    @staticmethod
    def get_branch_warehouse_ids(branch_id, tenant_id=None):
        """Active warehouse IDs within a branch scope; [-1] sentinel when empty."""
        wh_query = Warehouse.query.filter_by(is_active=True, branch_id=branch_id)
        if tenant_id is not None:
            wh_query = wh_query.filter(Warehouse.tenant_id == tenant_id)
        warehouse_ids = [w.id for w in wh_query.all()]
        return warehouse_ids or [-1]

    @staticmethod
    def get_tenant_warehouse(warehouse_id, tenant_id=None):
        """Fetch a single warehouse by id, optionally tenant-scoped (or None)."""
        query = Warehouse.query.filter_by(id=warehouse_id)
        if tenant_id is not None:
            query = query.filter_by(tenant_id=tenant_id)
        return query.first()

    @staticmethod
    def movements_query(
        tenant_id=None,
        warehouse_ids=None,
        product_id=None,
        movement_type=None,
        warehouse_id=None,
    ):
        """Tenant/branch/product-filtered stock-movement query, newest first."""
        query = StockMovement.query
        if tenant_id is not None:
            query = query.filter(StockMovement.tenant_id == tenant_id)
        if warehouse_ids is not None:
            query = query.filter(StockMovement.warehouse_id.in_(warehouse_ids))
        if product_id:
            query = query.filter_by(product_id=product_id)
        if movement_type:
            query = query.filter_by(movement_type=movement_type)
        if warehouse_id:
            query = query.filter_by(warehouse_id=warehouse_id)
        return query.order_by(StockMovement.created_at.desc())

    @staticmethod
    def list_active_warehouses():
        """Tenant-scoped active warehouses ordered by name."""
        from utils.tenanting import tenant_query

        return tenant_query(Warehouse).filter_by(is_active=True).order_by(Warehouse.name).all()

    @staticmethod
    def get_warehouse_stock_totals(warehouse_id):
        """Aggregate per-product quantities recorded for one warehouse."""
        return (
            db.session.query(
                StockMovement.product_id,
                db.func.sum(StockMovement.quantity).label("total_quantity"),
            )
            .filter_by(warehouse_id=warehouse_id)
            .group_by(StockMovement.product_id)
            .all()
        )

    @staticmethod
    def get_tenant_product(product_id, tenant_id=None):
        """Fetch a product by id scoped to the owning tenant (or None)."""
        return Product.query.filter_by(id=product_id, tenant_id=tenant_id).first()

    @staticmethod
    def list_parent_warehouses(tenant_id=None):
        """Active root warehouses available as parents, tenant-scoped."""
        parent_warehouses = Warehouse.query.filter_by(is_active=True, parent_id=None)
        if tenant_id is not None:
            parent_warehouses = parent_warehouses.filter(Warehouse.tenant_id == tenant_id)
        return parent_warehouses.all()

    @staticmethod
    def find_warehouse_by_code(code, tenant_id):
        """Duplicate-code lookup for warehouse creation (or None)."""
        return Warehouse.query.filter_by(code=code, tenant_id=tenant_id).first()

    @staticmethod
    def list_visible_warehouses(branch_id=None):
        """Tenant-scoped active warehouses for listing pages, optionally branch-filtered."""
        from utils.tenanting import tenant_query

        query = tenant_query(Warehouse).filter_by(is_active=True)
        if branch_id is not None:
            query = query.filter_by(branch_id=branch_id)
        return query.order_by(Warehouse.name).all()

    @staticmethod
    def pick_default_warehouse(branch_id=None):
        """Default destination warehouse: main first, else alphabetical fallback.

        Scoped to active warehouses and, when provided, the user's branch scope.
        """
        from utils.tenanting import tenant_query

        accessible_query = tenant_query(Warehouse).filter_by(is_active=True)
        if branch_id is not None:
            accessible_query = accessible_query.filter_by(branch_id=branch_id)
        warehouse = accessible_query.filter_by(is_main=True).first()
        if not warehouse:
            warehouse = accessible_query.order_by(Warehouse.name).first()
        return warehouse

    @staticmethod
    def warehouse_has_stock(warehouse_id):
        """True when any stock movement references the warehouse."""
        return StockMovement.query.filter_by(warehouse_id=warehouse_id).first() is not None

    @staticmethod
    def get_pws_row(tenant_id, product_id, warehouse_id):
        """Per-warehouse on-hand row for a tenant/product/warehouse triple (or None)."""
        return ProductWarehouseStock.query.filter_by(
            tenant_id=tenant_id,
            product_id=product_id,
            warehouse_id=warehouse_id,
        ).first()
