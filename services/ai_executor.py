"""
AI Executor — real CRUD operations using the proper ERP service layer.
Called by AIService._execute_ai_action (Groq path) and by enhanced ActionDispatcher handlers.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

from flask_babel import gettext
from flask_login import current_user as flask_user

from ai_knowledge.cognitive.read_cache import ai_write_transaction
from extensions import db
from utils.auth_helpers import is_platform_authority
from utils.currency_utils import resolve_tenant_base_currency
from utils.tenanting import get_active_tenant_id

logger = logging.getLogger(__name__)


class AIExecutorError(Exception):
    """Raised when an AI executor operation fails."""


class AIExecutor:
    """
    Executes real system operations on behalf of the AI assistant.
    Uses the proper service layer (SaleService, PurchaseService, etc.)
    for complex operations and ORM directly for simple CRUD.
    """

    def __init__(self, user=None):
        try:
            self.user = user or (flask_user if flask_user and flask_user.is_authenticated else None)
        except RuntimeError:
            self.user = user
        self.tenant_id = get_active_tenant_id(self.user)

    # ── helpers ────────────────────────────────────────────────

    def _require_tenant(self) -> int:
        if not self.tenant_id:
            raise AIExecutorError(gettext("لا يوجد تينانت نشط — يرجى تسجيل الدخول لشركة محددة"))
        return int(self.tenant_id)

    def _current_user_id(self):
        return getattr(self.user, "id", None)

    def _require_user_id(self):
        user_id = self._current_user_id()
        if not user_id:
            raise AIExecutorError(gettext("لا يمكن تنفيذ عملية مالية دون مستخدم موثّق"))
        return user_id

    def _current_branch_id(self):
        return getattr(self.user, "branch_id", None)

    def _can_see_costs(self) -> bool:
        try:
            if is_platform_authority(self.user):
                return True
        except Exception:
            logger.debug("Platform-authority check failed in AI executor", exc_info=True)
        check = getattr(self.user, "has_permission", None)
        if callable(check):
            try:
                return bool(check("view_costs"))
            except Exception:
                logger.debug("view_costs check failed in AI executor", exc_info=True)
        return False

    # ── CUSTOMER ───────────────────────────────────────────────

    def create_customer(
        self,
        name: str,
        phone: str = "",
        email: str = "",
        address: str = "",
        customer_type: str = "regular",
        credit_limit: float = 0,
    ) -> dict:
        self._require_tenant()
        from models import Customer

        if not name:
            raise AIExecutorError(gettext("اسم العميل مطلوب"))

        customer = Customer(
            tenant_id=self.tenant_id,
            name=name,
            phone=phone,
            email=email,
            address=address,
            customer_type=customer_type,
            credit_limit=Decimal(str(credit_limit)),
        )
        with ai_write_transaction("ai_create_customer", self.tenant_id):
            db.session.add(customer)
            db.session.flush()

        return {
            "success": True,
            "id": customer.id,
            "message": gettext(f'تم إنشاء العميل "{name}" بنجاح'),
            "customer": (customer.to_dict() if hasattr(customer, "to_dict") else {"id": customer.id, "name": name}),
        }

    def list_customers(self, search: str = "", limit: int = 20) -> dict:
        self._require_tenant()
        from models import Customer

        q = Customer.query.filter_by(tenant_id=self.tenant_id, is_active=True)
        if search:
            q = q.filter(Customer.name.ilike(f"%{search}%"))
        customers = q.order_by(Customer.name).limit(limit).all()

        return {
            "success": True,
            "customers": [
                {
                    "id": c.id,
                    "name": c.name,
                    "phone": c.phone,
                    "balance": float(c.balance or 0),
                }
                for c in customers
            ],
            "count": len(customers),
        }

    def get_customer_balance(self, name: str) -> dict:
        self._require_tenant()
        from models import Customer

        c = Customer.query.filter_by(tenant_id=self.tenant_id, name=name, is_active=True).first()
        if not c:
            raise AIExecutorError(gettext(f'العميل "{name}" غير موجود'))

        return {
            "success": True,
            "id": c.id,
            "name": c.name,
            "balance": float(c.balance or 0),
            "credit_limit": float(c.credit_limit or 0),
        }

    # ── PRODUCT ────────────────────────────────────────────────

    def create_product(
        self,
        name: str,
        sku: str = "",
        regular_price: float = 0,
        cost_price: float = 0,
        current_stock: float = 0,
        min_stock_alert: float = 0,
        unit: str = "piece",
        category_id: int | None = None,
        barcode: str = "",
    ) -> dict:
        self._require_tenant()
        from models import Product

        if not name:
            raise AIExecutorError(gettext("اسم المنتج مطلوب"))
        if regular_price <= 0:
            raise AIExecutorError(gettext("سعر البيع يجب أن يكون أكبر من صفر"))

        product = Product(
            tenant_id=self.tenant_id,
            name=name,
            sku=sku,
            barcode=barcode,
            regular_price=Decimal(str(regular_price)),
            cost_price=Decimal(str(cost_price)),
            current_stock=Decimal(str(current_stock)),
            min_stock_alert=Decimal(str(min_stock_alert)),
            unit=unit,
            category_id=category_id,
            is_active=True,
        )
        with ai_write_transaction("ai_create_product", self.tenant_id):
            db.session.add(product)
            db.session.flush()

        return {
            "success": True,
            "id": product.id,
            "message": gettext(f'تم إنشاء المنتج "{name}" بنجاح'),
            "product": {
                "id": product.id,
                "name": name,
                "sku": sku,
                "price": regular_price,
                "stock": current_stock,
            },
        }

    def list_products(self, search: str = "", limit: int = 20) -> dict:
        self._require_tenant()
        from models import Product

        q = Product.query.filter_by(tenant_id=self.tenant_id, is_active=True)
        if search:
            q = q.filter(Product.name.ilike(f"%{search}%"))
        products = q.order_by(Product.name).limit(limit).all()

        return {
            "success": True,
            "products": [
                {
                    "id": p.id,
                    "name": p.name,
                    "sku": p.sku,
                    "price": float(p.regular_price or 0),
                    "stock": float(p.current_stock or 0),
                }
                for p in products
            ],
            "count": len(products),
        }

    def check_stock(self) -> dict:
        self._require_tenant()
        from models import Product

        low = Product.query.filter(
            Product.tenant_id == self.tenant_id,
            Product.is_active,
            Product.current_stock <= Product.min_stock_alert,
        ).all()

        return {
            "success": True,
            "low_stock": [
                {
                    "name": p.name,
                    "stock": float(p.current_stock or 0),
                    "min": float(p.min_stock_alert or 0),
                }
                for p in low[:20]
            ],
            "count": len(low),
        }

    # ── SALE (uses SaleService for full accounting treatment) ──

    def create_sale(
        self,
        customer_name: str,
        product_lines: list[dict],
        payment_method: str = "cash",
        paid_amount: float = 0,
        notes: str = "",
    ) -> dict:
        self._require_tenant()
        from models import Customer, Product, User
        from services.sale_service import SaleService

        customer = Customer.query.filter_by(tenant_id=self.tenant_id, name=customer_name, is_active=True).first()
        if not customer:
            raise AIExecutorError(gettext(f'العميل "{customer_name}" غير موجود'))

        seller = self.user
        if not seller or not hasattr(seller, "id"):
            seller = User.query.filter_by(tenant_id=self.tenant_id, is_active=True).first()
            if not seller:
                raise AIExecutorError(gettext("لا يوجد مستخدم نشط لإنشاء الفاتورة"))

        lines_data = []
        for pl in product_lines:
            pname = pl.get("name", pl.get("product_name", ""))
            qty = pl.get("quantity", 1)
            product = Product.query.filter_by(tenant_id=self.tenant_id, name=pname, is_active=True).first()
            if not product:
                raise AIExecutorError(gettext(f'المنتج "{pname}" غير موجود'))

            lines_data.append(
                {
                    "product": product,
                    "quantity": qty,
                    "unit_price": pl.get("unit_price") or None,
                }
            )

        payment_data = None
        if paid_amount > 0:
            payment_data = {
                "amount": paid_amount,
                "payment_method": payment_method.lower(),
                "currency": resolve_tenant_base_currency(tenant_id=self.tenant_id),
            }

        with ai_write_transaction("ai_create_sale", self.tenant_id):
            sale = SaleService.create_sale(
                customer=customer,
                seller=seller,
                lines_data=lines_data,
                payment_data=payment_data,
                notes=notes,
            )

        return {
            "success": True,
            "sale_id": sale.id,
            "sale_number": sale.sale_number,
            "total": float(sale.total_amount or 0),
            "message": gettext(
                f"تم إنشاء الفاتورة رقم {sale.sale_number} بقيمة {float(sale.total_amount or 0):,.2f} درهم"
            ),
        }

    def list_sales(self, limit: int = 10) -> dict:
        self._require_tenant()
        from models import Sale

        sales = (
            Sale.query.filter_by(tenant_id=self.tenant_id, status="confirmed")
            .order_by(Sale.sale_date.desc())
            .limit(limit)
            .all()
        )

        return {
            "success": True,
            "sales": [
                {
                    "id": s.id,
                    "number": s.sale_number,
                    "customer": s.customer.name if s.customer else "",
                    "total": float(s.total_amount or 0),
                    "status": s.payment_status or "unpaid",
                    "date": str(s.sale_date)[:10],
                }
                for s in sales
            ],
        }

    # ── PAYMENT ───────────────────────────────────────────────

    def receive_payment(self, customer_name: str, amount: float, method: str = "cash", notes: str = "") -> dict:
        self._require_tenant()
        from models import Customer, Payment, Sale

        customer = Customer.query.filter_by(tenant_id=self.tenant_id, name=customer_name, is_active=True).first()
        if not customer:
            raise AIExecutorError(gettext(f'العميل "{customer_name}" غير موجود'))
        if amount <= 0:
            raise AIExecutorError(gettext("مبلغ الدفع يجب أن يكون أكبر من صفر"))

        amount_dec = Decimal(str(amount))

        user_id = self._require_user_id()
        payment_number = self._generate_number("PAY", Payment, tenant_id=self.tenant_id)
        with ai_write_transaction("ai_receive_payment", self.tenant_id):
            payment = Payment(
                tenant_id=self.tenant_id,
                payment_number=payment_number,
                payment_type="sale_payment",
                direction="incoming",
                customer_id=customer.id,
                amount=amount_dec,
                currency=resolve_tenant_base_currency(tenant_id=self.tenant_id),
                exchange_rate=Decimal("1"),
                amount_aed=amount_dec,
                payment_method=method.lower(),
                notes=notes,
                user_id=user_id,
                branch_id=self._current_branch_id(),
            )
            db.session.add(payment)
            db.session.flush()

            from services.customer_service import CustomerService

            CustomerService.adjust_balance(customer.id, -amount_dec, self._require_tenant())

            unpaid = (
                Sale.query.filter(
                    Sale.tenant_id == self.tenant_id,
                    Sale.customer_id == customer.id,
                    Sale.balance_due > 0,
                    Sale.status.in_(["confirmed", "active"]),
                )
                .order_by(Sale.sale_date)
                .all()
            )

            remaining = amount_dec
            for sale in unpaid:
                if remaining <= 0:
                    break
                due = sale.balance_due or Decimal("0")
                if remaining >= due:
                    sale.paid_amount = (sale.paid_amount or Decimal("0")) + due
                    sale.balance_due = Decimal("0")
                    sale.payment_status = "paid"
                    remaining -= due
                else:
                    sale.paid_amount = (sale.paid_amount or Decimal("0")) + remaining
                    sale.balance_due = due - remaining
                    sale.payment_status = "partial"
                    remaining = Decimal("0")
            db.session.flush()

        return {
            "success": True,
            "payment_id": payment.id,
            "payment_number": payment_number,
            "message": gettext(f"تم استلام {amount:,.2f} درهم من {customer_name}"),
        }

    # ── EXPENSE ───────────────────────────────────────────────

    def add_expense(
        self,
        description: str,
        amount: float,
        category_id: int | None = None,
        payment_method: str = "cash",
        notes: str = "",
    ) -> dict:
        self._require_tenant()
        from models import Expense, ExpenseCategory
        from utils.helpers import generate_number

        if not description:
            raise AIExecutorError(gettext("وصف المصروف مطلوب"))
        if amount <= 0:
            raise AIExecutorError(gettext("المبلغ يجب أن يكون أكبر من صفر"))

        if not category_id:
            cat = ExpenseCategory.query.filter_by(tenant_id=self.tenant_id).first()
            if not cat:
                raise AIExecutorError(gettext("لا يوجد تصنيف مصروفات — أنشئ تصنيفاً أولاً"))
            category_id = cat.id

        expense_number = generate_number(
            "EXP",
            Expense,
            "expense_number",
            branch_id=self._current_branch_id(),
            tenant_id=self.tenant_id,
        )
        amount_dec = Decimal(str(amount))
        user_id = self._require_user_id()
        with ai_write_transaction("ai_add_expense", self.tenant_id):
            expense = Expense(
                tenant_id=self.tenant_id,
                expense_number=expense_number,
                category_id=category_id,
                description=description,
                amount=amount_dec,
                currency=resolve_tenant_base_currency(tenant_id=self.tenant_id),
                exchange_rate=Decimal("1"),
                amount_aed=amount_dec,
                payment_method=payment_method.lower(),
                notes=notes,
                user_id=user_id,
                branch_id=self._current_branch_id(),
            )
            db.session.add(expense)
            db.session.flush()

        return {
            "success": True,
            "expense_id": expense.id,
            "expense_number": expense_number,
            "message": gettext(f'تم تسجيل المصروف "{description}" بقيمة {amount:,.2f} درهم'),
        }

    # ── SUPPLIER ──────────────────────────────────────────────

    def create_supplier(
        self,
        name: str,
        phone: str = "",
        email: str = "",
        company_name: str = "",
        tax_number: str = "",
    ) -> dict:
        self._require_tenant()
        from models import Supplier

        if not name:
            raise AIExecutorError(gettext("اسم المورد مطلوب"))

        supplier = Supplier(
            tenant_id=self.tenant_id,
            name=name,
            company_name=company_name,
            phone=phone,
            email=email,
            tax_number=tax_number,
            is_active=True,
        )
        with ai_write_transaction("ai_create_supplier", self.tenant_id):
            db.session.add(supplier)
            db.session.flush()

        return {
            "success": True,
            "id": supplier.id,
            "message": gettext(f'تم إنشاء المورد "{name}" بنجاح'),
        }

    # ── EMPLOYEE ──────────────────────────────────────────────

    def create_employee(
        self,
        name: str,
        phone: str = "",
        email: str = "",
        basic_salary: float = 0,
        employment_type: str = "salary",
    ) -> dict:
        self._require_tenant()
        from models.payroll import Employee

        if not name:
            raise AIExecutorError(gettext("اسم الموظف مطلوب"))

        employee = Employee(
            tenant_id=self.tenant_id,
            name=name,
            phone=phone,
            email=email,
            basic_salary=Decimal(str(basic_salary)),
            employment_type=employment_type,
            branch_id=self._current_branch_id(),
            is_active=True,
        )
        with ai_write_transaction("ai_create_employee", self.tenant_id):
            db.session.add(employee)
            db.session.flush()

        return {
            "success": True,
            "id": employee.id,
            "message": gettext(f'تم إنشاء الموظف "{name}" بنجاح'),
        }

    # ── PURCHASE (uses PurchaseService for full GL/stock) ─────

    def create_purchase(self, supplier_name: str, product_lines: list[dict], notes: str = "") -> dict:
        self._require_tenant()
        from models import Product, Supplier, Warehouse
        from services.purchase_service import PurchaseService

        supplier = Supplier.query.filter_by(tenant_id=self.tenant_id, name=supplier_name, is_active=True).first()
        if not supplier:
            raise AIExecutorError(gettext(f'المورد "{supplier_name}" غير موجود'))

        warehouse = Warehouse.query.filter_by(tenant_id=self.tenant_id, is_active=True, is_main=True).first()
        if not warehouse:
            warehouse = Warehouse.query.filter_by(tenant_id=self.tenant_id, is_active=True).first()
        if not warehouse:
            raise AIExecutorError(gettext("لا يوجد مستودع نشط — أنشئ مستودعاً أولاً"))

        lines_data = []
        for pl in product_lines:
            pname = pl.get("name", pl.get("product_name", ""))
            qty = pl.get("quantity", 1)
            cost = pl.get("unit_cost", 0)

            product = Product.query.filter_by(tenant_id=self.tenant_id, name=pname, is_active=True).first()
            if not product:
                raise AIExecutorError(gettext(f'المنتج "{pname}" غير موجود'))

            lines_data.append(
                {
                    "product_id": product.id,
                    "quantity": qty,
                    "unit_cost": cost,
                }
            )

        with ai_write_transaction("ai_create_purchase", self.tenant_id):
            purchase = PurchaseService.create_purchase(
                user=self.user,
                supplier_data={"supplier_id": supplier.id, "supplier_name": supplier.name},
                lines_data=lines_data,
                warehouse_id=warehouse.id,
                notes=notes,
            )

        return {
            "success": True,
            "purchase_id": purchase.id,
            "purchase_number": purchase.purchase_number,
            "message": gettext(f"تم إنشاء أمر الشراء رقم {purchase.purchase_number}"),
        }

    # ── SALES SUMMARY / PROFIT ────────────────────────────────

    def sales_summary(self) -> dict:
        self._require_tenant()
        from sqlalchemy import func

        from models import Sale

        total = (
            db.session.query(func.coalesce(func.sum(Sale.amount_aed), 0))
            .filter(
                Sale.tenant_id == self.tenant_id,
                Sale.status.in_(["confirmed", "active"]),
            )
            .scalar()
        )
        count = Sale.query.filter(
            Sale.tenant_id == self.tenant_id,
            Sale.status.in_(["confirmed", "active"]),
        ).count()

        return {
            "success": True,
            "total_sales": float(total or 0),
            "count": count,
        }

    def profit_summary(self) -> dict:
        self._require_tenant()
        # P2: cost prices and margins are privileged. The dispatcher and the
        # tool registry gate this too, but the executor is the last line of
        # defence for direct/native tool calls.
        if not self._can_see_costs():
            raise AIExecutorError(gettext("ليس لديك صلاحية الاطلاع على التكاليف وهامش الربح"))
        from sqlalchemy import func

        from models import Product, Sale, SaleLine

        total_revenue = (
            db.session.query(func.coalesce(func.sum(Sale.amount_aed), 0))
            .filter(
                Sale.tenant_id == self.tenant_id,
                Sale.status.in_(["confirmed", "active"]),
            )
            .scalar()
        )

        lines = (
            SaleLine.query.join(Sale)
            .filter(
                Sale.tenant_id == self.tenant_id,
                Sale.status.in_(["confirmed", "active"]),
            )
            .all()
        )

        total_cost = Decimal("0")
        for line in lines:
            product = Product.query.get(line.product_id)
            if product and product.cost_price:
                total_cost += (product.cost_price or Decimal("0")) * (line.quantity or 0)

        profit = (total_revenue or 0) - total_cost
        margin = float(profit / total_revenue * 100) if total_revenue else 0

        return {
            "success": True,
            "revenue": float(total_revenue or 0),
            "cost": float(total_cost),
            "profit": float(profit),
            "margin_percent": round(margin, 1),
        }

    # ── INTERNAL ──────────────────────────────────────────────

    @staticmethod
    def _generate_number(prefix: str, model_class, tenant_id=None) -> str:
        from utils.helpers import generate_number as gn

        tid = tenant_id if tenant_id is not None else getattr(flask_user, "tenant_id", None)
        try:
            return gn(
                prefix,
                model_class,
                f"{prefix.lower()}_number",
                tenant_id=tid,
            )
        except Exception:
            import secrets

            return f"{prefix}-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}-{secrets.randbelow(900) + 100}"


# Convenience singleton-pattern factory
_executor_cache: dict[tuple[int, int | None], AIExecutor] = {}


def get_ai_executor(user=None) -> AIExecutor:
    """Cache per (user, active tenant).

    P2: keying on user id alone let a platform user who switched companies
    keep an executor bound to the previous tenant — every later write then
    carried the stale ``tenant_id``.
    """
    uid = getattr(user or flask_user, "id", None)
    if uid:
        uid_int = int(uid)
        tenant_id = get_active_tenant_id(user)
        cache_key = (uid_int, int(tenant_id) if tenant_id is not None else None)
        if cache_key in _executor_cache:
            return _executor_cache[cache_key]
        ex = AIExecutor(user=user)
        _executor_cache[cache_key] = ex
        return ex
    ex = AIExecutor(user=user)
    return ex
