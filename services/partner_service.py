from __future__ import annotations

import logging
from contextvars import ContextVar
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask_babel import gettext
from sqlalchemy import case as sa_case
from sqlalchemy import func

from extensions import db
from services.gl_account_resolver import GLMappingError
from utils.auth_helpers import is_global_owner_user

logger = logging.getLogger(__name__)

# A compensating posting must not share the original accrual's GLRef: an
# auditor has to be able to tell an approval from its cancellation by
# reference type alone. The canonical GLRef table lives outside this module,
# so the reversal defines its own distinct canonical value here.
PARTNER_DISTRIBUTION_CANCEL_REF = "PartnerDistributionCancel"

# Types that may only be created from an approved distribution. A user with
# payment rights must not be able to invent a profit share or a commission.
DISTRIBUTION_RESTRICTED_TYPES = frozenset({"profit_share", "loss_share", "sale_commission"})
MANUAL_TRANSACTION_TYPES = frozenset({"adjustment", "withdrawal", "additional_investment", "deposit"})

# Request-scoped actor, bound by the route inside its atomic_transaction. A
# ContextVar keeps concurrent requests isolated without importing Flask in a
# service or changing the public method signatures existing callers use.
_current_actor: ContextVar[int | None] = ContextVar("partner_service_actor", default=None)


class PartnerService:
    @staticmethod
    def bind_actor(user_id: int | None):
        """Bind the acting user for the current request/transaction."""
        return _current_actor.set(user_id)

    @staticmethod
    def current_actor() -> int | None:
        return _current_actor.get()

    @staticmethod
    def _resolve_concept_account(concept: str, tenant_id, branch_id):
        from services.gl_service import GLService

        try:
            return GLService.get_account_code_for_concept(concept, tenant_id=tenant_id, branch_id=branch_id)
        except GLMappingError:
            return GLService.get_account_code_for_concept(concept, tenant_id=tenant_id)

    @staticmethod
    def _record_payment_metadata(dist, paid_by: int | None = None, paid_at=None) -> None:
        """Persist payer/time without a schema change (notes is the audit field)."""
        from datetime import datetime as _dt

        base = (getattr(dist, "notes", None) or "").split("\nPAYMENT_AUDIT|", 1)[0]
        actor = paid_by if paid_by is not None else PartnerService.current_actor()
        stamp = (paid_at or _dt.now(UTC)).isoformat()
        bits = []
        if actor is not None:
            bits.append(f"paid_by={actor}")
        bits.append(f"paid_at={stamp}")
        dist.notes = f"{base}\nPAYMENT_AUDIT|{'|'.join(bits)}".strip()

    # ── Period aggregation ──────────────────────────────────────

    @staticmethod
    def _months_in_period(period_start: date, period_end: date) -> int:
        """Calendar months touched by an inclusive period (minimum 1)."""
        if period_end < period_start:
            return 1
        return max((period_end.year - period_start.year) * 12 + (period_end.month - period_start.month) + 1, 1)

    @staticmethod
    def _approved_return_rows(tenant_id, period_start, period_end, scope_type, scope_id):
        """Approved return lines in a period, scoped by the ORIGINAL sale.

        Returns reduce scope revenue/COGS in the return period (the same
        convention as commission reversals), including returns of sales made
        in an earlier period. Cancelled/rejected returns never reduce.
        """
        from models import ProductReturn, ProductReturnLine, Sale, SaleLine

        rows = (
            db.session.query(
                ProductReturnLine.id,
                ProductReturnLine.quantity,
                ProductReturnLine.line_total,
                SaleLine.id,
                SaleLine.quantity,
                SaleLine.cost_price,
                Sale.exchange_rate,
                Sale.prices_include_vat,
                Sale.tax_rate,
                Sale.amount_aed,
                Sale.tax_amount,
            )
            .join(ProductReturn, ProductReturn.id == ProductReturnLine.return_id)
            .join(SaleLine, SaleLine.id == ProductReturnLine.sale_line_id)
            .join(Sale, Sale.id == SaleLine.sale_id)
            .filter(
                ProductReturn.tenant_id == tenant_id,
                ProductReturnLine.tenant_id == tenant_id,
                SaleLine.tenant_id == tenant_id,
                Sale.tenant_id == tenant_id,
                ProductReturn.sale_id == Sale.id,
                Sale.status == "confirmed",
                ProductReturn.status.in_(("approved", "completed")),
                func.date(ProductReturn.return_date) >= period_start,
                func.date(ProductReturn.return_date) <= period_end,
            )
        )
        if scope_type == "branch" and scope_id:
            rows = rows.filter(Sale.branch_id == scope_id)
        elif scope_type == "warehouse" and scope_id:
            rows = rows.filter(Sale.warehouse_id == scope_id)
        return rows.all()

    @staticmethod
    def get_scope_revenue(
        tenant_id: int,
        period_start: date,
        period_end: date,
        scope_type: str = "company",
        scope_id: int | None = None,
    ) -> Decimal:
        """Net revenue (VAT excluded) in base currency for a scope.

        VAT is a liability, never revenue, so it is stripped per row:
        ``amount_aed - tax_amount * exchange_rate`` (same linear conversion
        the sale used to compute ``amount_aed``). Discounts are already
        netted in ``amount_aed`` at sale time.
        """
        from models import Sale

        if scope_type == "warehouse" and scope_id:
            from models import SaleLine

            # Net of VAT: prices already including VAT are spread back with
            # the sale's own statutory rate; otherwise the tax was extra.
            q = (
                db.session.query(
                    func.sum(
                        (SaleLine.line_total * func.coalesce(Sale.exchange_rate, 1))
                        / sa_case(
                            (
                                Sale.prices_include_vat.is_(True),
                                1 + func.coalesce(Sale.tax_rate, 0) / 100,
                            ),
                            else_=1,
                        )
                    )
                )
                .select_from(SaleLine)
                .join(Sale, SaleLine.sale_id == Sale.id)
                .filter(
                    Sale.tenant_id == tenant_id,
                    Sale.status == "confirmed",
                    func.date(Sale.sale_date) >= period_start,
                    func.date(Sale.sale_date) <= period_end,
                    Sale.warehouse_id == scope_id,
                )
            )
            gross = q.scalar() or Decimal("0")
            return gross - PartnerService._return_revenue_reduction(
                tenant_id, period_start, period_end, scope_type, scope_id
            )

        net_amount = Sale.amount_aed - Sale.tax_amount * func.coalesce(Sale.exchange_rate, 1)
        q = db.session.query(func.sum(net_amount)).filter(
            Sale.tenant_id == tenant_id,
            Sale.status == "confirmed",
            func.date(Sale.sale_date) >= period_start,
            func.date(Sale.sale_date) <= period_end,
        )
        if scope_type == "branch" and scope_id:
            q = q.filter(Sale.branch_id == scope_id)
        result = q.scalar() or Decimal("0")
        return result - PartnerService._return_revenue_reduction(
            tenant_id, period_start, period_end, scope_type, scope_id
        )

    @staticmethod
    def _return_revenue_reduction(tenant_id, period_start, period_end, scope_type, scope_id) -> Decimal:
        """VAT-excluded revenue reversed by approved returns in the period.

        Warehouse scope mirrors its gross basis (line totals, VAT stripped
        when prices include VAT); company/branch mirror theirs (the sale's
        net amount spread by returned-quantity ratio, so invoice discounts
        are already reflected).
        """
        reduction = Decimal("0")
        for row in PartnerService._approved_return_rows(tenant_id, period_start, period_end, scope_type, scope_id):
            (_rid, ret_qty, ret_total, _line_id, sold_qty, _cost, fx, inclusive, rate, sale_aed, sale_tax) = row
            sold = Decimal(str(sold_qty or 0))
            returned = Decimal(str(ret_qty or 0))
            if sold <= Decimal("0") or returned <= Decimal("0"):
                continue
            ratio = min(returned / sold, Decimal("1"))
            fx_dec = Decimal(str(fx or 1))
            if scope_type == "warehouse" and scope_id:
                gross = Decimal(str(ret_total or 0)) * fx_dec
                if inclusive:
                    gross = gross / (Decimal("1") + Decimal(str(rate or 0)) / Decimal("100"))
                reduction += gross.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            else:
                net_sale = Decimal(str(sale_aed or 0)) - Decimal(str(sale_tax or 0)) * fx_dec
                reduction += (net_sale * ratio).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        return reduction

    @staticmethod
    def _return_cogs_reduction(tenant_id, period_start, period_end, scope_type, scope_id) -> Decimal:
        """COGS restored to inventory by approved returns in the period."""
        returned_by_line: dict[int, Decimal] = {}
        cost_by_line: dict[int, Decimal] = {}
        sold_by_line: dict[int, Decimal] = {}
        for row in PartnerService._approved_return_rows(tenant_id, period_start, period_end, scope_type, scope_id):
            (_rid, ret_qty, _ret_total, line_id, sold_qty, cost, _fx, _incl, _rate, _aed, _tax) = row
            returned_by_line[line_id] = returned_by_line.get(line_id, Decimal("0")) + Decimal(str(ret_qty or 0))
            cost_by_line[line_id] = Decimal(str(cost or 0))
            sold_by_line[line_id] = Decimal(str(sold_qty or 0))
        reduction = Decimal("0")
        for line_id, returned in returned_by_line.items():
            effective = min(returned, sold_by_line[line_id])
            if effective > Decimal("0"):
                reduction += (effective * cost_by_line[line_id]).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        return reduction

    @staticmethod
    def get_scope_cogs(
        tenant_id: int,
        period_start: date,
        period_end: date,
        scope_type: str = "company",
        scope_id: int | None = None,
    ) -> Decimal:
        from models import Sale, SaleLine

        q = (
            db.session.query(func.sum(SaleLine.quantity * func.coalesce(SaleLine.cost_price, 0)))
            .join(Sale, SaleLine.sale_id == Sale.id)
            .filter(
                SaleLine.tenant_id == tenant_id,
                Sale.status == "confirmed",
                func.date(Sale.sale_date) >= period_start,
                func.date(Sale.sale_date) <= period_end,
            )
        )
        if scope_type == "branch" and scope_id:
            q = q.filter(Sale.branch_id == scope_id)
        elif scope_type == "warehouse" and scope_id:
            q = q.filter(Sale.warehouse_id == scope_id)
        result = q.scalar() or Decimal("0")
        return result - PartnerService._return_cogs_reduction(tenant_id, period_start, period_end, scope_type, scope_id)

    @staticmethod
    def get_scope_expenses(
        tenant_id: int,
        period_start: date,
        period_end: date,
        scope_type: str = "company",
        scope_id: int | None = None,
    ) -> Decimal:
        from models import Expense

        if scope_type == "warehouse" and not scope_id:
            raise ValueError("A warehouse scope requires a warehouse ID.")
        q = db.session.query(func.sum(Expense.amount_aed)).filter(
            Expense.tenant_id == tenant_id,
            Expense.is_reversed.is_(False),
            Expense.status == "confirmed",
            func.date(Expense.expense_date) >= period_start,
            func.date(Expense.expense_date) <= period_end,
        )
        if scope_type == "branch" and scope_id:
            q = q.filter(Expense.branch_id == scope_id)
        elif scope_type == "warehouse" and scope_id:
            q = q.filter(Expense.warehouse_id == scope_id)
        result = q.scalar() or Decimal("0")
        return result

    @staticmethod
    def get_scope_commissions(
        tenant_id: int,
        period_start: date,
        period_end: date,
        scope_type: str = "company",
        scope_id: int | None = None,
    ) -> Decimal:
        """Product commissions accrued for a scope in a period, net of returns.

        Product commissions are a real cost of the sale (Dr COMMISSION_EXPENSE
        at order time), so a company-level distribution must not allocate a
        profit that this leg already took. Returns reverse the original
        commission in the period of the return, using the same rounding as
        the return journal.
        """
        from models import PartnerCommissionEntry, Sale

        q = (
            db.session.query(func.coalesce(func.sum(PartnerCommissionEntry.commission_amount_aed), Decimal("0")))
            .join(Sale, PartnerCommissionEntry.sale_id == Sale.id)
            .filter(
                PartnerCommissionEntry.tenant_id == tenant_id,
                Sale.tenant_id == tenant_id,
                Sale.status == "confirmed",
                func.date(Sale.sale_date) >= period_start,
                func.date(Sale.sale_date) <= period_end,
            )
        )
        if scope_type == "branch" and scope_id:
            q = q.filter(Sale.branch_id == scope_id)
        elif scope_type == "warehouse" and scope_id:
            q = q.filter(Sale.warehouse_id == scope_id)
        gross = q.scalar() or Decimal("0")

        from models import ProductReturn, ProductReturnLine, SaleLine

        # Returns in this period claw back their proportional share, including
        # returns of sales made in an earlier period.
        return_rows = (
            db.session.query(
                ProductReturnLine.id,
                ProductReturnLine.quantity,
                SaleLine.quantity,
                PartnerCommissionEntry.commission_amount_aed,
            )
            .join(ProductReturn, ProductReturn.id == ProductReturnLine.return_id)
            .join(SaleLine, SaleLine.id == ProductReturnLine.sale_line_id)
            .join(Sale, Sale.id == SaleLine.sale_id)
            .join(
                PartnerCommissionEntry,
                PartnerCommissionEntry.sale_line_id == SaleLine.id,
            )
            .filter(
                ProductReturn.tenant_id == tenant_id,
                ProductReturnLine.tenant_id == tenant_id,
                SaleLine.tenant_id == tenant_id,
                Sale.tenant_id == tenant_id,
                PartnerCommissionEntry.tenant_id == tenant_id,
                PartnerCommissionEntry.sale_id == Sale.id,
                ProductReturn.sale_id == Sale.id,
                Sale.status == "confirmed",
                ProductReturn.status.in_(("approved", "completed")),
                func.date(ProductReturn.return_date) >= period_start,
                func.date(ProductReturn.return_date) <= period_end,
            )
        )
        if scope_type == "branch" and scope_id:
            return_rows = return_rows.filter(Sale.branch_id == scope_id)
        elif scope_type == "warehouse" and scope_id:
            return_rows = return_rows.filter(Sale.warehouse_id == scope_id)
        reversed_by_line: dict[int, Decimal] = {}
        for return_line_id, ret_qty, sold_qty, commission in return_rows.all():
            sold = Decimal(str(sold_qty or 0))
            returned = Decimal(str(ret_qty or 0))
            if sold <= Decimal("0") or returned <= Decimal("0"):
                continue
            ratio = returned / sold
            if ratio > Decimal("1"):
                ratio = Decimal("1")
            reversed_by_line[return_line_id] = (
                reversed_by_line.get(return_line_id, Decimal("0")) + Decimal(str(commission or 0)) * ratio
            )
        reversed_total = sum(
            (value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP) for value in reversed_by_line.values()),
            Decimal("0"),
        )
        # A return can occur in a later period than the original commission.
        # Its reversal is then a negative commission expense for this period.
        return gross - reversed_total

    @staticmethod
    def calculate_scope_profit(
        tenant_id: int,
        period_start: date,
        period_end: date,
        scope_type: str = "company",
        scope_id: int | None = None,
    ) -> dict:
        """Return full P&L for a scope."""
        revenue = PartnerService.get_scope_revenue(tenant_id, period_start, period_end, scope_type, scope_id)
        cogs = PartnerService.get_scope_cogs(tenant_id, period_start, period_end, scope_type, scope_id)
        expenses = PartnerService.get_scope_expenses(tenant_id, period_start, period_end, scope_type, scope_id)
        commissions = PartnerService.get_scope_commissions(tenant_id, period_start, period_end, scope_type, scope_id)
        gross_profit = revenue - cogs
        net_profit = gross_profit - expenses - commissions
        return {
            "revenue": float(revenue),
            "cogs": float(cogs),
            "expenses": float(expenses),
            "commissions": float(commissions),
            "gross_profit": float(gross_profit),
            "net_profit": float(net_profit),
        }

    @staticmethod
    def _scope_rank(scope_type: str | None) -> int:
        """Sequential allocation order: smallest scope first."""
        return {"warehouse": 0, "branch": 1, "company": 2}.get(scope_type or "company", 2)

    @staticmethod
    def _active_window(partner, period_start: date, period_end: date):
        """Overlap of the partner's active window with the period, or None.

        Partners outside the period get no distribution; a partner who joined
        or left mid-period is prorated by actual active days.
        """
        start = getattr(partner, "start_date", None)
        end = getattr(partner, "end_date", None)
        overlap_start = max(period_start, start) if isinstance(start, date) else period_start
        overlap_end = min(period_end, end) if isinstance(end, date) else period_end
        if overlap_end < overlap_start:
            return None
        return overlap_start, overlap_end

    @staticmethod
    def _warehouse_branch_id(tenant_id: int, warehouse_id: int | None):
        if not warehouse_id:
            return None
        try:
            from models import Warehouse

            warehouse = db.session.get(Warehouse, warehouse_id)
            if warehouse is not None and getattr(warehouse, "tenant_id", tenant_id) == tenant_id:
                return getattr(warehouse, "branch_id", None)
        except Exception:
            logger.debug("Warehouse branch lookup failed for warehouse %s", warehouse_id, exc_info=True)
        return None

    # ── Distribution creation ───────────────────────────────────

    @staticmethod
    def create_distributions(
        tenant_id: int,
        period_start: date,
        period_end: date,
        created_by: int | None = None,
    ) -> list[int]:
        """Create draft distributions for ALL active partners for the period.

        Allocation is sequential — warehouse, then branch, then company —
        because a warehouse's profit is part of its branch's profit, which is
        part of the company's. Smaller-scope entitlements reduce the larger
        pot instead of paying the same profit twice. The fixed amount is paid
        before the profit percentage (on the remainder), is prorated by
        actual active days, and losses are borne sequentially on the same
        remainder. Validates per-scope share totals ≤ 100%.
        """
        from models import Partner, PartnerProfitDistribution

        partners = Partner.query.filter_by(
            tenant_id=tenant_id,
            is_active=True,
        ).all()

        if not partners:
            return []

        scope_totals: dict[tuple[str, int | None], Decimal] = {}
        for p in partners:
            key = (getattr(p, "scope_type", "company") or "company", getattr(p, "scope_id", None))
            scope_totals[key] = scope_totals.get(key, Decimal("0")) + Decimal(
                str(getattr(p, "share_percentage", 0) or 0)
            )
        for (scope_type, scope_id), total_share_pct in scope_totals.items():
            if total_share_pct > Decimal("100"):
                scope_label = f"{scope_type}/{scope_id}"
                raise ValueError(
                    gettext(f"إجمالي نسب الأرباح في النطاق ({scope_label}) يتجاوز 100%: {total_share_pct}%")
                )

        period_days = max((period_end - period_start).days + 1, 1)
        eligible = []
        for partner in partners:
            window = PartnerService._active_window(partner, period_start, period_end)
            if window is not None:
                eligible.append((partner, window))
        eligible.sort(key=lambda item: PartnerService._scope_rank(getattr(item[0], "scope_type", "company")))

        pnl_cache: dict[tuple[str, int | None], dict] = {}
        branch_alloc: dict[int, Decimal] = {}
        company_alloc = Decimal("0")

        distribution_ids = []
        for partner, (overlap_start, overlap_end) in eligible:
            # Skip if already exists for this period
            existing = PartnerProfitDistribution.query.filter_by(
                partner_id=partner.id,
                period_start=period_start,
                period_end=period_end,
            ).first()
            if existing:
                continue

            scope_type = getattr(partner, "scope_type", "company") or "company"
            scope_id = getattr(partner, "scope_id", None)
            cache_key = (scope_type, scope_id)
            if cache_key not in pnl_cache:
                try:
                    pnl_cache[cache_key] = PartnerService.calculate_scope_profit(
                        tenant_id,
                        period_start,
                        period_end,
                        scope_type,
                        scope_id,
                    )
                except Exception as exc:
                    raise ValueError(
                        gettext(f"فشل حساب أرباح النطاق للشريك {partner.id} ({scope_type}/{scope_id}): {exc}")
                    ) from exc
            pnl = pnl_cache[cache_key]

            scope_net = Decimal(str(pnl["net_profit"]))
            if scope_type == "branch":
                base_net = scope_net - branch_alloc.get(int(scope_id) if scope_id is not None else 0, Decimal("0"))
            elif scope_type == "company":
                base_net = scope_net - company_alloc
            else:
                base_net = scope_net
            total_commissions_dec = Decimal(str(pnl.get("commissions", 0) or 0))

            share_pct = Decimal(str(partner.share_percentage or 0))
            expense_pct = Decimal(str(partner.expense_share_percentage or 0))
            loss_pct = Decimal(str(partner.loss_share_percentage or 0))
            # The fixed amount is monthly and prorated by actual active days.
            overlap_days = (overlap_end - overlap_start).days + 1
            fixed = (
                Decimal(str(partner.fixed_monthly_amount or 0))
                * Decimal(PartnerService._months_in_period(period_start, period_end))
                * Decimal(overlap_days)
                / Decimal(period_days)
            ).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            threshold = Decimal(str(partner.min_profit_threshold or 0))

            share_amount = Decimal("0")
            # Scope net profit already includes the complete operating expense.
            # Deducting a second expense share from the partner's net share
            # would charge the same cost twice. Keep the percentage on the
            # distribution as historical contract metadata, not a second debit.
            expense_share = Decimal("0")
            loss_share = Decimal("0")

            if base_net > 0:
                if base_net >= threshold:
                    distributable = max(base_net - fixed, Decimal("0"))
                    share_amount = (distributable * share_pct / 100).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            elif base_net < 0:
                if loss_pct <= Decimal("0"):
                    raise ValueError(
                        gettext(f"الشريك {partner.id} ليس لديه نسبة تحمل خسارة بينما صافي الربح سالب ({base_net})")
                    )
                loss_share = (abs(base_net) * loss_pct / 100).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

            net_due = share_amount - expense_share - loss_share + fixed

            dist = PartnerProfitDistribution(
                tenant_id=tenant_id,
                partner_id=partner.id,
                period_start=period_start,
                period_end=period_end,
                scope_type=scope_type,
                scope_id=scope_id,
                total_revenue=pnl["revenue"],
                total_cogs=pnl["cogs"],
                total_expenses=pnl["expenses"],
                total_commissions=total_commissions_dec,
                net_profit=pnl["net_profit"],
                share_percentage=share_pct,
                share_amount=share_amount,
                expense_share_percentage=expense_pct,
                expense_share_amount=expense_share,
                loss_share_percentage=loss_pct,
                loss_share_amount=loss_share,
                fixed_amount=fixed,
                net_due=net_due,
                status="draft",
                created_by=created_by,
            )
            db.session.add(dist)
            db.session.flush()
            distribution_ids.append(dist.id)

            if scope_type == "warehouse":
                warehouse_branch = PartnerService._warehouse_branch_id(tenant_id, scope_id)
                if warehouse_branch is not None:
                    branch_alloc[warehouse_branch] = branch_alloc.get(warehouse_branch, Decimal("0")) + net_due
                company_alloc += net_due
            elif scope_type == "branch":
                company_alloc += net_due

        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush partner profit distributions")
            raise

        return distribution_ids

    # ── Distribution lifecycle ──────────────────────────────────

    @staticmethod
    def _distribution_branch(tenant_id) -> int | None:
        from utils.tax_settings import _resolve_main_branch

        return _resolve_main_branch(tenant_id)

    @staticmethod
    def approve_distribution(
        dist_id: int,
        approved_by: int,
        tenant_id: int | None = None,
        *,
        approver=None,
        approver_is_owner: bool | None = None,
    ) -> bool:
        from models import Partner, PartnerProfitDistribution, PartnerTransaction

        dist = db.session.get(PartnerProfitDistribution, dist_id)
        if not dist or dist.status != "draft":
            return False
        if tenant_id is not None and dist.tenant_id != tenant_id:
            return False
        # Segregation of duties: the creator cannot approve their own draft.
        # Only a platform owner/developer may override that rule. Strict int
        # comparison also keeps ORM values distinct from test doubles.
        creator = getattr(dist, "created_by", None)
        if isinstance(creator, int) and creator == int(approved_by):
            if approver_is_owner is None:
                if approver is not None:
                    approver_is_owner = is_global_owner_user(approver)
                else:
                    from models import User

                    actor = db.session.get(User, approved_by)
                    approver_is_owner = is_global_owner_user(actor) if actor else False
            if not approver_is_owner:
                return False

        dist.status = "approved"
        dist.approved_by = approved_by
        dist.approved_at = datetime.now(UTC)
        net = float(dist.net_due)
        if net != 0:
            tx_type = "profit_share" if net > 0 else "loss_share"
            tx = PartnerTransaction(
                tenant_id=dist.tenant_id,
                partner_id=dist.partner_id,
                distribution_id=dist.id,
                transaction_type=tx_type,
                amount=abs(net) if net > 0 else -abs(net),
                amount_base=abs(net) if net > 0 else -abs(net),
                transaction_date=dist.period_end,
                notes=gettext(f"توزيع فترة {dist.period_start} – {dist.period_end}"),
            )
            db.session.add(tx)
            partner = db.session.get(Partner, dist.partner_id)
            if partner:
                old_bal = Decimal(str(partner.current_balance or 0))
                new_bal = old_bal + Decimal(str(tx.amount))
                partner.current_balance = new_bal
                partner.total_profit_received = Decimal(str(partner.total_profit_received or 0)) + (
                    Decimal(str(tx.amount)) if net > 0 else Decimal("0")
                )
                partner.total_loss_borne = Decimal(str(partner.total_loss_borne or 0)) + (
                    abs(Decimal(str(tx.amount))) if net < 0 else Decimal("0")
                )
                tx.balance_after = new_bal

            # Gl accrual: credit the partner's current account so the GL and
            # the partner ledger agree, instead of only debiting at payment
            # time (which left the GL partner account permanently short).
            # Positive entitlements accrue a commission expense; a loss share
            # nets against the same expense (the partner funds the loss).
            from services.gl_posting import post_or_fail
            from services.gl_service import GLService
            from utils.gl_reference_types import GLRef

            amt = Decimal(str(abs(net))).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            try:
                branch_id = PartnerService._distribution_branch(dist.tenant_id)
            except Exception:
                branch_id = None
            partner_account = GLService.get_account_code_for_concept(
                "PARTNER_CURRENT_ACCOUNT", tenant_id=dist.tenant_id, branch_id=branch_id
            )
            commission_account = GLService.get_account_code_for_concept(
                "COMMISSION_EXPENSE", tenant_id=dist.tenant_id, branch_id=branch_id
            )
            if net > 0:
                lines = [
                    {
                        "account": commission_account,
                        "concept_code": "COMMISSION_EXPENSE",
                        "debit": amt,
                        "description": gettext(f"استحقاق توزيع شريك #{dist.id}"),
                    },
                    {
                        "account": partner_account,
                        "concept_code": "PARTNER_CURRENT_ACCOUNT",
                        "credit": amt,
                        "description": gettext(f"استحقاق توزيع شريك #{dist.id}"),
                    },
                ]
            else:
                lines = [
                    {
                        "account": partner_account,
                        "concept_code": "PARTNER_CURRENT_ACCOUNT",
                        "debit": amt,
                        "description": gettext(f"تحميل خسارة شريك #{dist.id}"),
                    },
                    {
                        "account": commission_account,
                        "concept_code": "COMMISSION_EXPENSE",
                        "credit": amt,
                        "description": gettext(f"تحميل خسارة شريك #{dist.id}"),
                    },
                ]
            post_or_fail(
                lines,
                description=gettext(f"استحقاق توزيع شريك #{dist.id}"),
                reference_type=GLRef.PARTNER_DISTRIBUTION,
                reference_id=dist.id,
                tenant_id=dist.tenant_id,
                branch_id=branch_id,
            )

        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush partner distribution approval")
            raise

        return True

    @staticmethod
    def pay_distribution(
        dist_id: int,
        tenant_id: int | None = None,
        *,
        paid_by: int | None = None,
        paid_at=None,
    ) -> bool:
        from models import PartnerProfitDistribution
        from services.gl_posting import post_or_fail
        from services.gl_service import GLService
        from utils.gl_reference_types import GLRef

        dist = db.session.get(PartnerProfitDistribution, dist_id)
        if not dist or dist.status != "approved":
            return False
        if tenant_id is not None and dist.tenant_id != tenant_id:
            return False

        dist.status = "paid"
        PartnerService._record_payment_metadata(dist, paid_by=paid_by, paid_at=paid_at)
        net = float(dist.net_due)
        if net > 0:
            amount = abs(net)
            branch_id = PartnerService._distribution_branch(dist.tenant_id)
            try:
                partner_account = GLService.get_account_code_for_concept(
                    "PARTNER_CURRENT_ACCOUNT", tenant_id=dist.tenant_id, branch_id=branch_id
                )
            except GLMappingError:
                partner_account = GLService.get_account_code_for_concept(
                    "PARTNER_CURRENT_ACCOUNT", tenant_id=dist.tenant_id
                )
            bank_account = GLService.get_default_liquidity_account(
                "bank", tenant_id=dist.tenant_id, branch_id=branch_id
            )
            lines = [
                {
                    "account": partner_account,
                    "concept_code": "PARTNER_CURRENT_ACCOUNT",
                    "debit": amount,
                    "description": gettext(f"دفع مستحق شريك - توزيع {dist.id}"),
                },
                {
                    "account": bank_account,
                    "concept_code": "BANK",
                    "credit": amount,
                    "description": gettext(f"دفع مستحق شريك - توزيع {dist.id}"),
                },
            ]
            post_or_fail(
                lines,
                description=gettext(f"دفع توزيع شريك #{dist.id}"),
                reference_type=GLRef.PARTNER_DISTRIBUTION,
                reference_id=dist.id,
                tenant_id=dist.tenant_id,
                branch_id=branch_id,
            )
            # Settle the partner ledger: payment reduces the accrued balance
            # and is written to the statement so current_balance, the
            # transaction ledger and the GL all agree.
            from models import Partner, PartnerTransaction

            partner = db.session.get(Partner, dist.partner_id)
            if partner:
                amt = Decimal(str(amount)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                new_bal = Decimal(str(partner.current_balance or 0)) - amt
                tx = PartnerTransaction(
                    tenant_id=dist.tenant_id,
                    partner_id=dist.partner_id,
                    distribution_id=dist.id,
                    transaction_type="withdrawal",
                    amount=-amt,
                    amount_base=-amt,
                    balance_after=new_bal,
                    transaction_date=datetime.now(UTC).date(),
                    notes=gettext(f"دفع توزيع {dist.period_start} – {dist.period_end}"),
                )
                db.session.add(tx)
                partner.current_balance = new_bal
                partner.total_withdrawals = Decimal(str(partner.total_withdrawals or 0)) + amt
        # A negative (loss) entitlement is absorbed at accrual time — there
        # is no cash leg, so marking it paid only closes the lifecycle.
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush partner distribution payment")
            raise

        return True

    # ── Distribution cancellation / reversal ──────────────────

    @staticmethod
    def reverse_distribution(dist_id: int, tenant_id: int | None = None, *, reversed_by=None) -> bool:
        """Unwind an approved distribution in the caller's transaction.

        The accrual GL entry is compensated with a *different* GLRef, the
        distribution ledger gets an opposite entry, the cached partner balance
        moves back, and the distribution is marked cancelled. A paid
        distribution is never touched: cash has already left the business.
        """
        from models import Partner, PartnerProfitDistribution, PartnerTransaction
        from services.gl_posting import post_or_fail

        dist = db.session.get(PartnerProfitDistribution, dist_id)
        if not dist or dist.status != "approved":
            return False
        if tenant_id is not None and dist.tenant_id != tenant_id:
            return False
        already = PartnerTransaction.query.filter_by(
            tenant_id=dist.tenant_id,
            distribution_id=dist.id,
            transaction_type="distribution_reversal",
        ).first()
        if already:
            return False

        net = Decimal(str(dist.net_due or 0)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        original = (
            PartnerTransaction.query.filter(
                PartnerTransaction.tenant_id == dist.tenant_id,
                PartnerTransaction.distribution_id == dist.id,
                PartnerTransaction.transaction_type.in_(("profit_share", "loss_share")),
            )
            .order_by(PartnerTransaction.id.desc())
            .first()
        )
        if original is not None:
            amount = Decimal(str(original.amount_base or 0)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            partner = db.session.get(Partner, dist.partner_id)
            new_bal = Decimal(str(partner.current_balance or 0)) - amount if partner else Decimal("0")
            reversal = PartnerTransaction(
                tenant_id=dist.tenant_id,
                partner_id=dist.partner_id,
                distribution_id=dist.id,
                transaction_type="distribution_reversal",
                amount=-amount,
                amount_base=-amount,
                balance_after=new_bal,
                transaction_date=datetime.now(UTC).date(),
                notes=gettext(f"عكس توزيع #{dist.id}"),
                created_by=reversed_by,
            )
            db.session.add(reversal)
            if partner is not None:
                partner.current_balance = new_bal
                if net > 0:
                    partner.total_profit_received = max(
                        Decimal("0"),
                        Decimal(str(partner.total_profit_received or 0)) - amount,
                    )
                elif net < 0:
                    partner.total_loss_borne = max(
                        Decimal("0"),
                        Decimal(str(partner.total_loss_borne or 0)) - abs(amount),
                    )
                reversal.balance_after = new_bal

        if net != 0:
            try:
                branch_id = PartnerService._distribution_branch(dist.tenant_id)
            except Exception:
                branch_id = None
            partner_account = PartnerService._resolve_concept_account(
                "PARTNER_CURRENT_ACCOUNT", dist.tenant_id, branch_id
            )
            commission_account = PartnerService._resolve_concept_account(
                "COMMISSION_EXPENSE", dist.tenant_id, branch_id
            )
            description = gettext(f"عكس استحقاق توزيع شريك #{dist.id}")
            if net > 0:
                # Original: Dr expense / Cr partner. Reversal: the mirror.
                lines = [
                    {
                        "account": partner_account,
                        "concept_code": "PARTNER_CURRENT_ACCOUNT",
                        "debit": net,
                        "description": description,
                    },
                    {
                        "account": commission_account,
                        "concept_code": "COMMISSION_EXPENSE",
                        "credit": net,
                        "description": description,
                    },
                ]
            else:
                # Original: Dr partner / Cr expense. Reversal: the mirror.
                lines = [
                    {
                        "account": commission_account,
                        "concept_code": "COMMISSION_EXPENSE",
                        "debit": abs(net),
                        "description": description,
                    },
                    {
                        "account": partner_account,
                        "concept_code": "PARTNER_CURRENT_ACCOUNT",
                        "credit": abs(net),
                        "description": description,
                    },
                ]
            post_or_fail(
                lines,
                description=description,
                reference_type=PARTNER_DISTRIBUTION_CANCEL_REF,
                reference_id=dist.id,
                tenant_id=dist.tenant_id,
                branch_id=branch_id,
            )

        dist.status = "cancelled"
        dist.updated_at = datetime.now(UTC)
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush partner distribution reversal")
            raise
        return True

    @staticmethod
    def cancel_distribution(dist_id: int, tenant_id: int | None = None, *, cancelled_by=None) -> bool:
        """Cancel a draft outright, or reverse an approved distribution."""
        from models import PartnerProfitDistribution

        dist = db.session.get(PartnerProfitDistribution, dist_id)
        if not dist or dist.status not in ("draft", "approved"):
            return False
        if tenant_id is not None and dist.tenant_id != tenant_id:
            return False
        if dist.status == "approved":
            return PartnerService.reverse_distribution(dist_id, tenant_id=tenant_id, reversed_by=cancelled_by)
        dist.status = "cancelled"
        dist.updated_at = datetime.now(UTC)
        db.session.flush()
        return True

    # ── Manual transactions ───────────────────────────────────

    @staticmethod
    def add_transaction(
        partner_id: int,
        transaction_type: str,
        amount: Decimal,
        currency: str | None = None,
        exchange_rate: Decimal = Decimal("1"),
        notes: str = "",
        created_by: int | None = None,
        reference_number: str = "",
        tenant_id: int | None = None,
        distribution_id: int | None = None,
    ) -> int | None:
        from models import Partner, PartnerProfitDistribution, PartnerTransaction
        from utils.currency_utils import get_system_default_currency

        if transaction_type not in MANUAL_TRANSACTION_TYPES | DISTRIBUTION_RESTRICTED_TYPES:
            return None
        if not currency:
            currency = get_system_default_currency()
        partner = db.session.get(Partner, partner_id)
        if not partner:
            return None
        if tenant_id is not None and partner.tenant_id != tenant_id:
            return None
        if transaction_type in DISTRIBUTION_RESTRICTED_TYPES:
            if not distribution_id:
                return None
            dist = db.session.get(PartnerProfitDistribution, int(distribution_id))
            if (
                not dist
                or dist.partner_id != partner.id
                or dist.tenant_id != partner.tenant_id
                or dist.status not in ("approved", "paid")
            ):
                return None

        amount_base = (amount * exchange_rate).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        old_bal = Decimal(str(partner.current_balance or 0))
        new_bal = old_bal + amount_base

        tx = PartnerTransaction(
            tenant_id=partner.tenant_id,
            partner_id=partner_id,
            transaction_type=transaction_type,
            amount=amount,
            currency=currency,
            exchange_rate=exchange_rate,
            amount_base=amount_base,
            balance_after=new_bal,
            notes=notes,
            created_by=created_by,
            reference_number=reference_number,
            distribution_id=int(distribution_id) if distribution_id else None,
        )
        db.session.add(tx)
        db.session.flush()
        partner.current_balance = new_bal
        if transaction_type == "withdrawal":
            partner.total_withdrawals = Decimal(str(partner.total_withdrawals or 0)) + abs(amount_base)
        elif transaction_type in ("additional_investment", "deposit"):
            partner.total_additional_investment = Decimal(str(partner.total_additional_investment or 0)) + amount_base
        if amount_base != 0:
            from services.gl_posting import post_or_fail
            from services.gl_service import GLService
            from utils.gl_reference_types import GLRef
            from utils.tax_settings import _resolve_main_branch

            branch_id = _resolve_main_branch(partner.tenant_id)
            try:
                partner_account = GLService.get_account_code_for_concept(
                    "PARTNER_CURRENT_ACCOUNT", tenant_id=partner.tenant_id, branch_id=branch_id
                )
            except GLMappingError:
                partner_account = GLService.get_account_code_for_concept(
                    "PARTNER_CURRENT_ACCOUNT", tenant_id=partner.tenant_id
                )
            bank_account = GLService.get_default_liquidity_account(
                "bank", tenant_id=partner.tenant_id, branch_id=branch_id
            )
            amt = float(abs(amount_base))
            if amount_base > 0:
                lines = [
                    {
                        "account": bank_account,
                        "concept_code": "BANK",
                        "debit": amt,
                        "description": notes or f"{transaction_type} - شريك {partner_id}",
                    },
                    {
                        "account": partner_account,
                        "concept_code": "PARTNER_CURRENT_ACCOUNT",
                        "credit": amt,
                        "description": notes or f"{transaction_type} - شريك {partner_id}",
                    },
                ]
            else:
                lines = [
                    {
                        "account": partner_account,
                        "concept_code": "PARTNER_CURRENT_ACCOUNT",
                        "debit": amt,
                        "description": notes or f"{transaction_type} - شريك {partner_id}",
                    },
                    {
                        "account": bank_account,
                        "concept_code": "BANK",
                        "credit": amt,
                        "description": notes or f"{transaction_type} - شريك {partner_id}",
                    },
                ]
            post_or_fail(
                lines,
                description=gettext(f"حركة شريك - {transaction_type} #{tx.id}"),
                reference_type=GLRef.PARTNER_TRANSACTION,
                reference_id=tx.id,
                tenant_id=partner.tenant_id,
                branch_id=branch_id,
            )
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush partner manual transaction")
            raise

        return tx.id

    # ── Reports ─────────────────────────────────────────────────

    @staticmethod
    def get_partner_statement(partner_id: int, start_date: date, end_date: date) -> dict:
        """Full statement for a partner in a date range."""
        from models import Partner, PartnerTransaction

        partner = db.session.get(Partner, partner_id)
        if not partner:
            return {}

        all_txs = (
            PartnerTransaction.query.filter(
                PartnerTransaction.partner_id == partner_id,
                PartnerTransaction.tenant_id == partner.tenant_id,
                PartnerTransaction.transaction_date <= end_date,
            )
            .order_by(PartnerTransaction.transaction_date, PartnerTransaction.id)
            .all()
        )

        def _in_period(tx) -> bool:
            value = getattr(tx, "transaction_date", None)
            if not isinstance(value, date):
                return True
            return value >= start_date

        txs = [t for t in all_txs if _in_period(t)]

        total_credit = sum(float(t.amount_base) for t in txs if float(t.amount_base) > 0)
        total_debit = sum(abs(float(t.amount_base)) for t in txs if float(t.amount_base) < 0)

        # Stored balance_after was computed at write time (insertion order),
        # but rows are displayed in transaction-date order. A back-dated
        # distribution or commission therefore makes it wrong. Rebuild the
        # running balance in display order without mutating ORM rows - a
        # later flush must never persist a display-only value. The ledger is
        # the source of truth (the repair migration rebuilds it from zero), so
        # do not anchor on the cached current_balance, which may be stale.
        class _StatementLine:
            def __init__(self, tx, balance):
                self._tx = tx
                self.balance_after = balance

            def __getattr__(self, name):
                return getattr(self._tx, name)

        running = Decimal("0")
        display_rows = []
        opening_balance = 0.0
        # An empty ledger gives the cached balance nothing to contradict; use
        # it as the closing figure in that one case.
        closing_balance = float(partner.current_balance or 0) if not all_txs else 0.0
        for tx in all_txs:
            running += Decimal(str(tx.amount_base or 0))
            if isinstance(getattr(tx, "transaction_date", None), date) and tx.transaction_date < start_date:
                opening_balance = float(running)
                closing_balance = float(running)
                continue
            display_rows.append(_StatementLine(tx, running))
            closing_balance = float(running)

        return {
            "partner": partner,
            "transactions": display_rows,
            "total_credit": total_credit,
            "total_debit": total_debit,
            "net_movement": total_credit - total_debit,
            "opening_balance": opening_balance,
            "closing_balance": closing_balance,
        }

    @staticmethod
    def get_partner_activity(partner_id, tid):
        """Latest distributions (12) and transactions (20), tenant-scoped."""
        from models import PartnerProfitDistribution, PartnerTransaction

        dists_q = PartnerProfitDistribution.query.filter_by(partner_id=partner_id)
        if tid is not None:
            dists_q = dists_q.filter(PartnerProfitDistribution.tenant_id == tid)
        latest_dists = dists_q.order_by(PartnerProfitDistribution.period_end.desc()).limit(12).all()

        txs_q = PartnerTransaction.query.filter_by(partner_id=partner_id)
        if tid is not None:
            txs_q = txs_q.filter(PartnerTransaction.tenant_id == tid)
        latest_txs = txs_q.order_by(PartnerTransaction.transaction_date.desc()).limit(20).all()

        return latest_dists, latest_txs

    @staticmethod
    def link_product_partner(partner_id: int, customer_id: int, tenant_id: int | None = None) -> bool:
        """Link a product-level partner (Customer) to a company-level Partner.

        The same human can hold both roles; this records that fact so the
        unified statement can report both earnings streams together. The link
        is tenant-scoped: a customer from another tenant can never attach.
        """
        from models import Customer, Partner

        partner = db.session.get(Partner, partner_id)
        customer = db.session.get(Customer, customer_id)
        if not partner or not customer:
            return False
        if tenant_id is not None and partner.tenant_id != tenant_id:
            return False
        if customer.tenant_id != partner.tenant_id:
            return False
        if customer.customer_type not in ("partner", "merchant"):
            return False
        customer.partner_id = partner.id
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush product-partner link")
            raise
        return True

    @staticmethod
    def unlink_product_partner(customer_id: int, *, partner_id: int, tenant_id: int | None = None) -> bool:
        from models import Customer

        customer = db.session.get(Customer, customer_id)
        if not customer:
            return False
        if tenant_id is not None and customer.tenant_id != tenant_id:
            return False
        if customer.partner_id != partner_id:
            return False
        customer.partner_id = None
        try:
            db.session.flush()
        except Exception:
            logger.exception("Failed to flush product-partner unlink")
            raise
        return True

    @staticmethod
    def get_unified_statement(partner_id: int, tenant_id: int | None = None) -> dict:
        """One-person view mixing both roles.

        Company-level earnings (approved distribution net dues + current
        balance; drafts reported separately as ``draft_total``) plus
        product-level earnings (per-line commissions of every linked
        customer, net of return reversals), tenant-scoped. Returns amounts
        in base currency; a partner with no linked customer still returns
        their company figures alone. ``combined_total`` is the net payable
        across both roles, not a lifetime gross.
        """
        from models import Customer, Partner, PartnerCommissionEntry, PartnerProfitDistribution

        partner = db.session.get(Partner, partner_id)
        if not partner:
            return {}
        if tenant_id is not None and partner.tenant_id != tenant_id:
            return {}

        dists = (
            PartnerProfitDistribution.query.filter_by(partner_id=partner.id, tenant_id=partner.tenant_id)
            .order_by(PartnerProfitDistribution.period_start.desc())
            .all()
        )
        linked_customers = Customer.query.filter_by(partner_id=partner.id, tenant_id=partner.tenant_id).all()
        customer_ids = [c.id for c in linked_customers]
        product_commissions = Decimal("0")
        product_reversed = Decimal("0")
        if customer_ids:
            product_commissions = db.session.query(
                func.coalesce(func.sum(PartnerCommissionEntry.commission_amount_aed), Decimal("0"))
            ).filter(
                PartnerCommissionEntry.tenant_id == partner.tenant_id,
                PartnerCommissionEntry.partner_customer_id.in_(customer_ids),
            ).scalar() or Decimal("0")
            from models import ProductReturn, ProductReturnLine, Sale, SaleLine

            reversed_rows = (
                db.session.query(
                    ProductReturnLine.id,
                    ProductReturnLine.quantity,
                    SaleLine.quantity,
                    PartnerCommissionEntry.commission_amount_aed,
                )
                .join(ProductReturn, ProductReturn.id == ProductReturnLine.return_id)
                .join(SaleLine, SaleLine.id == ProductReturnLine.sale_line_id)
                .join(Sale, Sale.id == SaleLine.sale_id)
                .join(
                    PartnerCommissionEntry,
                    PartnerCommissionEntry.sale_line_id == SaleLine.id,
                )
                .filter(
                    ProductReturn.tenant_id == partner.tenant_id,
                    ProductReturnLine.tenant_id == partner.tenant_id,
                    SaleLine.tenant_id == partner.tenant_id,
                    Sale.tenant_id == partner.tenant_id,
                    PartnerCommissionEntry.tenant_id == partner.tenant_id,
                    PartnerCommissionEntry.partner_customer_id.in_(customer_ids),
                    ProductReturn.sale_id == Sale.id,
                    Sale.status == "confirmed",
                    ProductReturn.status.in_(("approved", "completed")),
                )
                .all()
            )
            reversed_by_line: dict[int, Decimal] = {}
            for return_line_id, ret_qty, sold_qty, commission in reversed_rows:
                sold = Decimal(str(sold_qty or 0))
                returned = Decimal(str(ret_qty or 0))
                if sold <= Decimal("0") or returned <= Decimal("0"):
                    continue
                ratio = min(returned / sold, Decimal("1"))
                reversed_by_line[return_line_id] = (
                    reversed_by_line.get(return_line_id, Decimal("0")) + Decimal(str(commission or 0)) * ratio
                )
            product_reversed = sum(
                (value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP) for value in reversed_by_line.values()),
                Decimal("0"),
            )
        product_net = product_commissions - product_reversed
        # Net payable is approved (drafts are not entitlements yet) and uses
        # net_due (fixed amounts and borne losses included), not share alone.
        company_total = sum(
            (Decimal(str(d.net_due or 0)) for d in dists if getattr(d, "status", "draft") != "draft"),
            Decimal("0"),
        )
        draft_total = sum(
            (Decimal(str(d.net_due or 0)) for d in dists if getattr(d, "status", "draft") == "draft"),
            Decimal("0"),
        )
        return {
            "partner": partner,
            "distributions": dists,
            "linked_customers": [
                {"id": c.id, "name": c.name, "customer_type": c.customer_type} for c in linked_customers
            ],
            "company_total": float(company_total),
            "draft_total": float(draft_total),
            "current_balance": float(partner.current_balance or 0),
            "product_commissions_total": float(product_net),
            "product_commissions_gross": float(product_commissions),
            "product_commissions_reversed": float(product_reversed),
            # Net payable across both roles: approved distribution entitlements
            # plus product commissions net of return reversals.
            "combined_total": float(company_total + product_net),
        }

    @staticmethod
    def list_distributions(tid, status="", *, page=None, per_page=None):
        """Tenant-scoped distribution history, newest period first.

        The default keeps the historical 200-row behaviour; callers that pass
        ``page``/``per_page`` get a bounded slice of the same ordered query.
        """
        from models import PartnerProfitDistribution

        q = PartnerProfitDistribution.query.filter_by(tenant_id=tid)
        if status:
            q = q.filter_by(status=status)
        q = q.order_by(PartnerProfitDistribution.period_end.desc(), PartnerProfitDistribution.id.desc())
        if page is None:
            return q.limit(200).all()
        page = max(int(page or 1), 1)
        size = min(max(int(per_page or 20), 1), 100)
        return q.offset((page - 1) * size).limit(size).all()

    @staticmethod
    def count_distributions(tid, status=""):
        from models import PartnerProfitDistribution

        q = PartnerProfitDistribution.query.filter_by(tenant_id=tid)
        if status:
            q = q.filter_by(status=status)
        return q.count()

    @staticmethod
    def list_linkable_customers(tid):
        """Product-level partner customers of this tenant eligible for a link."""
        from models import Customer

        if tid is None:
            return []
        return (
            Customer.query.filter(
                Customer.tenant_id == tid,
                Customer.is_active.is_(True),
                Customer.customer_type.in_(("partner", "merchant")),
            )
            .order_by(Customer.name)
            .all()
        )

    @staticmethod
    def list_linked_customers(partner_id, tid):
        from models import Customer

        q = Customer.query.filter(Customer.partner_id == partner_id)
        if tid is not None:
            q = q.filter(Customer.tenant_id == tid)
        return q.order_by(Customer.name).all()
