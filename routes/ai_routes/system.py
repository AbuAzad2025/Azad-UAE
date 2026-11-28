"""AI system data query routes (customer, product, sales lookups)."""

import logging

from flask import request
from flask_babel import gettext
from flask_login import login_required

from ai_knowledge.analytics.data_analyzer import data_analyzer
from ai_knowledge.core.system_integration import system_integrator
from utils.api_response import error_response, success_response
from utils.decorators import permission_required

from .blueprint import ai_bp

logger = logging.getLogger(__name__)


def _fail(exc):
    """P2: log the real exception server-side, return a localized generic error.

    Echoing ``str(e)`` leaked SQL/model internals (and sometimes tenant data)
    straight to the client. ``logger.exception`` keeps the diagnostic detail in
    the server log where it belongs.
    """
    logger.exception("AI system/data endpoint failed: %s", exc)
    return error_response(
        message=gettext("حدث خطأ أثناء معالجة الطلب. يرجى المحاولة مرة أخرى."),
        status_code=500,
    )


@ai_bp.route("/system/customer-balance/<customer_name>")
@login_required
@permission_required("manage_customers")
def get_customer_balance(customer_name):
    """جلب رصيد العميل بدقة"""
    try:
        result = system_integrator.get_customer_balance(customer_name)
        return success_response(data=result)
    except Exception as e:
        return _fail(e)


@ai_bp.route("/system/customer-debt/<int:customer_id>")
@login_required
@permission_required("manage_customers")
def analyze_customer_debt(customer_id):
    """تحليل ديون العميل بالتفصيل"""
    try:
        result = data_analyzer.analyze_customer_debt(customer_id)
        return success_response(data=result)
    except Exception as e:
        return _fail(e)


@ai_bp.route("/system/product-stock/<product_name>")
@login_required
@permission_required("manage_products")
def get_product_stock(product_name):
    """جلب مخزون المنتج بدقة"""
    try:
        result = system_integrator.get_product_stock(product_name)
        return success_response(data=result)
    except Exception as e:
        return _fail(e)


@ai_bp.route("/system/summary")
@login_required
@permission_required("view_reports")
def get_system_summary():
    """ملخص النظام الشامل"""
    try:
        result = system_integrator.get_system_summary()
        financial_result = system_integrator.get_financial_summary()

        return success_response(
            data={
                "summary": result.get("summary", {}),
                "financial": financial_result.get("financial", {}),
            },
        )
    except Exception as e:
        return _fail(e)


@ai_bp.route("/system/search/<search_term>")
@login_required
@permission_required("view_reports")
def search_system_data(search_term):
    """البحث في بيانات النظام"""
    try:
        result = system_integrator.search_data(search_term)
        return success_response(data=result)
    except Exception as e:
        return _fail(e)


@ai_bp.route("/system/add-customer", methods=["POST"])
@login_required
@permission_required("manage_customers")
def add_customer():
    """إضافة عميل جديد"""
    try:
        data = request.get_json(silent=True)
        result = system_integrator.add_customer(data)
        return success_response(data=result)
    except Exception as e:
        return _fail(e)


@ai_bp.route("/data/analyze-sales")
@login_required
@permission_required("view_reports")
def analyze_sales_performance():
    """تحليل أداء المبيعات"""
    try:
        period_days = request.args.get("period", 30, type=int)
        result = data_analyzer.analyze_sales_performance(period_days)
        return success_response(data=result)
    except Exception as e:
        return _fail(e)


@ai_bp.route("/data/analyze-products")
@login_required
@permission_required("view_products")
def analyze_product_performance():
    """تحليل أداء المنتجات"""
    try:
        product_id = request.args.get("product_id", type=int)
        result = data_analyzer.analyze_product_performance(product_id)
        return success_response(data=result)
    except Exception as e:
        return _fail(e)


@ai_bp.route("/data/financial-ratios")
@login_required
@permission_required("view_reports")
def get_financial_ratios():
    """النسب المالية"""
    try:
        result = data_analyzer.get_financial_ratios()
        return success_response(data=result)
    except Exception as e:
        return _fail(e)
