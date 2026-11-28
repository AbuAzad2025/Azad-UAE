"""
📊 محلل البيانات - Data Analyzer
أزاد يحلل البيانات بدقة عالية
"""

import statistics
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any


def _active_tenant_id():
    """P2: resolve the request tenant without importing Flask at module load."""
    try:
        from utils.tenanting import get_active_tenant_id

        return get_active_tenant_id()
    except Exception:
        return None


class DataAnalyzer:
    """محلل البيانات لأزاد"""

    def __init__(self):
        pass

    @staticmethod
    def analyze_customer_debt(customer_id):
        """تحليل ديون العميل بالتفصيل"""
        try:
            from extensions import db
            from models import Customer, Sale

            tid = _active_tenant_id()
            customer = db.session.get(Customer, customer_id)
            if not customer or (tid is not None and int(getattr(customer, "tenant_id", 0) or 0) != int(tid)):
                return {"success": False, "error": "العميل غير موجود"}

            # المبيعات غير المدفوعة بالكامل — P2: tenant-scoped read.
            criteria = [Sale.customer_id == customer_id, Sale.paid_amount < Sale.total_amount]
            if tid is not None:
                criteria.append(Sale.tenant_id == tid)
            unpaid_sales = Sale.query.filter(*criteria).all()

            # تفصيل الديون
            debt_details = []
            total_debt = Decimal("0")

            for sale in unpaid_sales:
                remaining_amount = sale.total_amount - sale.paid_amount
                days_overdue = (datetime.now() - sale.created_at).days

                debt_details.append(
                    {
                        "sale_id": sale.id,
                        "sale_date": sale.created_at.strftime("%Y-%m-%d"),
                        "total_amount": float(sale.total_amount),
                        "paid_amount": float(sale.paid_amount),
                        "remaining_amount": float(remaining_amount),
                        "days_overdue": days_overdue,
                        "status": "متأخر" if days_overdue > 30 else "عادي",
                    }
                )

                total_debt += remaining_amount

            # إحصائيات الديون
            if debt_details:
                avg_debt_amount = statistics.mean([d["remaining_amount"] for d in debt_details])
                max_debt_amount = max([d["remaining_amount"] for d in debt_details])
                overdue_count = len([d for d in debt_details if d["days_overdue"] > 30])
            else:
                avg_debt_amount = 0
                max_debt_amount = 0
                overdue_count = 0

            return {
                "success": True,
                "customer": {
                    "id": customer.id,
                    "name": customer.name,
                    "total_debt": float(total_debt),
                },
                "debt_analysis": {
                    "total_debt": float(total_debt),
                    "unpaid_sales_count": len(debt_details),
                    "avg_debt_amount": avg_debt_amount,
                    "max_debt_amount": max_debt_amount,
                    "overdue_count": overdue_count,
                    "debt_details": debt_details,
                },
            }

        except Exception as e:
            return {"success": False, "error": f"خطأ في تحليل ديون العميل: {str(e)}"}

    @staticmethod
    def analyze_sales_performance(period_days=30):
        """تحليل أداء المبيعات"""
        try:
            from models import Sale

            start_date = datetime.now() - timedelta(days=period_days)

            # المبيعات في الفترة — P2: tenant-scoped read.
            criteria = [Sale.created_at >= start_date]
            tid = _active_tenant_id()
            if tid is not None:
                criteria.append(Sale.tenant_id == tid)
            sales = Sale.query.filter(*criteria).all()

            if not sales:
                return {
                    "success": True,
                    "analysis": {
                        "period_days": period_days,
                        "total_sales": 0,
                        "total_amount": 0,
                        "avg_daily_sales": 0,
                        "trend": "لا توجد بيانات",
                    },
                }

            # إحصائيات أساسية
            total_sales = len(sales)
            total_amount = sum(float(sale.total_amount) for sale in sales)
            avg_daily_sales = total_amount / period_days

            # المبيعات اليومية
            daily_sales: dict[date, float] = {}
            for sale in sales:
                date_key = sale.created_at.date()
                if date_key not in daily_sales:
                    daily_sales[date_key] = 0
                daily_sales[date_key] += float(sale.total_amount)

            # تحليل الاتجاه
            daily_amounts = list(daily_sales.values())
            if len(daily_amounts) > 1:
                recent_avg = statistics.mean(daily_amounts[-7:])  # آخر أسبوع
                earlier_avg = statistics.mean(daily_amounts[:-7]) if len(daily_amounts) > 7 else recent_avg

                if recent_avg > earlier_avg * 1.1:
                    trend = "تصاعدي"
                elif recent_avg < earlier_avg * 0.9:
                    trend = "تنازلي"
                else:
                    trend = "مستقر"
            else:
                trend = "غير محدد"

            # أفضل العملاء
            customer_sales: dict[str, float] = {}
            for sale in sales:
                if sale.customer:
                    customer_name = sale.customer.name
                    if customer_name not in customer_sales:
                        customer_sales[customer_name] = 0
                    customer_sales[customer_name] += float(sale.total_amount)

            top_customers = sorted(customer_sales.items(), key=lambda x: x[1], reverse=True)[:5]

            return {
                "success": True,
                "analysis": {
                    "period_days": period_days,
                    "total_sales": total_sales,
                    "total_amount": total_amount,
                    "avg_daily_sales": avg_daily_sales,
                    "trend": trend,
                    "top_customers": [{"name": name, "amount": amount} for name, amount in top_customers],
                    "daily_sales_count": len(daily_sales),
                },
            }

        except Exception as e:
            return {"success": False, "error": f"خطأ في تحليل أداء المبيعات: {str(e)}"}

    @staticmethod
    def analyze_product_performance(product_id=None):
        """تحليل أداء المنتجات"""
        try:
            from models import Product, Sale, SaleLine

            tid = _active_tenant_id()
            if product_id:
                # تحليل منتج محدد — P2: reject cross-tenant ids.
                product = Product.query.get(product_id)
                if not product or (tid is not None and int(getattr(product, "tenant_id", 0) or 0) != int(tid)):
                    return {"success": False, "error": "المنتج غير موجود"}

                # المبيعات للمنتج
                line_criteria = [SaleLine.product_id == product_id]
                if tid is not None:
                    line_criteria.append(SaleLine.tenant_id == tid)
                sales_lines = SaleLine.query.filter(*line_criteria).all()

                total_quantity_sold = sum(line.quantity for line in sales_lines)
                total_revenue = sum(float(line.line_total) for line in sales_lines)

                # آخر مبيعات
                recent_sales = (
                    SaleLine.query.filter(*line_criteria).join(Sale).order_by(Sale.created_at.desc()).limit(5).all()
                )

                return {
                    "success": True,
                    "product": {
                        "id": product.id,
                        "name": product.name,
                        "sku": product.sku,
                        "current_stock": product.current_stock,
                    },
                    "performance": {
                        "total_quantity_sold": total_quantity_sold,
                        "total_revenue": total_revenue,
                        "avg_price": (total_revenue / total_quantity_sold if total_quantity_sold > 0 else 0),
                        "sales_count": len(sales_lines),
                    },
                    "recent_sales": [
                        {
                            "sale_id": line.sale_id,
                            "quantity": line.quantity,
                            "unit_price": float(line.unit_price),
                            "total": float(line.line_total),
                            "date": line.sale.created_at.strftime("%Y-%m-%d"),
                        }
                        for line in recent_sales
                    ],
                }
            else:
                # تحليل جميع المنتجات — P2: tenant-scoped reads.
                products_query = Product.query
                if tid is not None:
                    products = products_query.filter(Product.tenant_id == tid).all()
                else:
                    products = products_query.all()
                product_performance = []

                for product in products:
                    line_criteria = [SaleLine.product_id == product.id]
                    if tid is not None:
                        line_criteria.append(SaleLine.tenant_id == tid)
                    sales_lines = SaleLine.query.filter(*line_criteria).all()

                    if sales_lines:
                        total_sold = sum(line.quantity for line in sales_lines)
                        total_revenue = sum(float(line.line_total) for line in sales_lines)

                        product_performance.append(
                            {
                                "id": product.id,
                                "name": product.name,
                                "sku": product.sku,
                                "current_stock": product.current_stock,
                                "total_sold": total_sold,
                                "total_revenue": total_revenue,
                                "sales_count": len(sales_lines),
                            }
                        )

                # ترتيب حسب الإيرادات
                product_performance.sort(key=lambda x: x["total_revenue"], reverse=True)

                return {
                    "success": True,
                    "top_products": product_performance[:10],  # أفضل 10 منتجات
                    "total_products": len(products),
                    "analyzed_products": len(product_performance),
                }

        except Exception as e:
            return {"success": False, "error": f"خطأ في تحليل أداء المنتجات: {str(e)}"}

    @staticmethod
    def analyze_payment_patterns(customer_id=None):
        """تحليل أنماط الدفع"""
        try:
            from models import Customer, Payment

            tid = _active_tenant_id()
            if customer_id:
                # تحليل عميل محدد — P2: tenant-scoped.
                customer = Customer.query.get(customer_id)
                if not customer or (tid is not None and int(getattr(customer, "tenant_id", 0) or 0) != int(tid)):
                    return {"success": False, "error": "العميل غير موجود"}

                criteria = [Payment.sale.has(customer_id=customer_id)]
                if tid is not None:
                    criteria.append(Payment.tenant_id == tid)
                payments = Payment.query.filter(*criteria).all()
            else:
                # تحليل جميع المدفوعات — P2: tenant-scoped.
                query = Payment.query
                payments = query.filter(Payment.tenant_id == tid).all() if tid is not None else query.all()

            if not payments:
                return {
                    "success": True,
                    "analysis": {
                        "total_payments": 0,
                        "payment_methods": {},
                        "avg_payment_amount": 0,
                    },
                }

            # تحليل طرق الدفع
            payment_methods: dict[str, dict[str, Any]] = {}
            total_amount = Decimal("0")

            for payment in payments:
                method = payment.payment_method
                if method not in payment_methods:
                    payment_methods[method] = {"count": 0, "amount": Decimal("0")}

                payment_methods[method]["count"] += 1
                payment_methods[method]["amount"] += payment.amount
                total_amount += payment.amount

            # تحويل إلى قائمة
            method_analysis = []
            for method, data in payment_methods.items():
                method_analysis.append(
                    {
                        "method": method,
                        "count": data["count"],
                        "total_amount": float(data["amount"]),
                        "percentage": (float(data["amount"] / total_amount * 100) if total_amount > 0 else 0),
                    }
                )

            method_analysis.sort(key=lambda x: x["total_amount"], reverse=True)

            return {
                "success": True,
                "analysis": {
                    "total_payments": len(payments),
                    "total_amount": float(total_amount),
                    "avg_payment_amount": float(total_amount / len(payments)),
                    "payment_methods": method_analysis,
                    "customer_id": customer_id,
                },
            }

        except Exception as e:
            return {"success": False, "error": f"خطأ في تحليل أنماط الدفع: {str(e)}"}

    @staticmethod
    def get_financial_ratios():
        """الحصول على النسب المالية"""
        try:
            from extensions import db
            from models import Customer, Payment, Product, Sale

            # P2: every aggregate is tenant-scoped when a tenant is active.
            tid = _active_tenant_id()
            sales_q = db.session.query(db.func.sum(Sale.total_amount))
            payments_q = db.session.query(db.func.sum(Payment.amount))
            if tid is not None:
                sales_q = sales_q.filter(Sale.tenant_id == tid)
                payments_q = payments_q.filter(Payment.tenant_id == tid)

            # المبيعات
            total_sales = sales_q.scalar() or Decimal("0")

            # المدفوعات
            total_payments = payments_q.scalar() or Decimal("0")

            # الذمم المدينة
            receivables = total_sales - total_payments

            # العملاء
            customers_q = Customer.query
            total_customers = (
                customers_q.filter(Customer.tenant_id == tid).count() if tid is not None else customers_q.count()
            )

            # المنتجات
            products_q = Product.query
            total_products = (
                products_q.filter(Product.tenant_id == tid).count() if tid is not None else products_q.count()
            )

            # النسب المالية
            ratios = {
                "collection_rate": (float(total_payments / total_sales * 100) if total_sales > 0 else 0),
                "avg_sales_per_customer": (float(total_sales / total_customers) if total_customers > 0 else 0),
                "receivables_ratio": (float(receivables / total_sales * 100) if total_sales > 0 else 0),
                "product_diversity": total_products,
            }

            return {
                "success": True,
                "ratios": ratios,
                "summary": {
                    "total_sales": float(total_sales),
                    "total_payments": float(total_payments),
                    "total_receivables": float(receivables),
                    "total_customers": total_customers,
                    "total_products": total_products,
                },
            }

        except Exception as e:
            return {"success": False, "error": f"خطأ في حساب النسب المالية: {str(e)}"}


# إنشاء مثيل عالمي
data_analyzer = DataAnalyzer()
