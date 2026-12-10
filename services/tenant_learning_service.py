"""Learn about a tenant from its own data, within its scope and limits.

The assistant already learns from web sources and from its own answers. This
module adds the tenant's own data as a source: aggregate facts (counts, top
categories, best sellers) are written as ordinary ``AiMemory`` rows of that
tenant only, so ``quick_learner`` can answer from them.

Every read goes through ``tenant_query`` (the tenant ORM scope), every write
carries the tenant id, and a hard cap bounds how many facts one run may store.
No personal or credential tables are read: the facts are business aggregates.
"""

from __future__ import annotations

import logging

from extensions import db
from models.ai import AiMemory
from utils.tenanting import tenant_query

logger = logging.getLogger(__name__)

MAX_TENANT_MEMORIES = 40
CATEGORY = "tenant_data"
SOURCE = "tenant_data"
KEY_PREFIX = "بيانات الشركة: "


def _upsert(label: str, value: str, tenant_id: int) -> bool:
    """Create or refresh one tenant-data memory; never over another source."""
    key = (KEY_PREFIX + label)[:255]
    existing = tenant_query(AiMemory).filter(AiMemory.tenant_id == tenant_id, AiMemory.key == key).first()
    if existing is not None:
        if existing.source != SOURCE:
            return False
        if existing.value != value:
            existing.value = value
            existing.is_active = True
            db.session.flush()
        return True
    db.session.add(
        AiMemory(
            key=key,
            value=value[:4000],
            category=CATEGORY,
            tenant_id=tenant_id,
            confidence=0.9,
            source=SOURCE,
            is_active=True,
        )
    )
    db.session.flush()
    return True


def _count(query) -> int:
    try:
        return int(query.count() or 0)
    except Exception:
        logger.debug("Tenant learning count failed", exc_info=True)
        return 0


def _product_facts(tenant_id: int) -> list[tuple[str, str]]:
    from models import Product

    facts = [
        ("عدد المنتجات النشطة", str(_count(tenant_query(Product).filter(Product.is_active.is_(True))))),
    ]
    try:
        rows = (
            tenant_query(Product)
            .with_entities(Product.category_id, db.func.count(Product.id))
            .group_by(Product.category_id)
            .order_by(db.func.count(Product.id).desc())
            .limit(5)
            .all()
        )
        from models import ProductCategory

        names = []
        for category_id, count in rows:
            category = db.session.get(ProductCategory, category_id) if category_id else None
            label = (getattr(category, "name_ar", None) or getattr(category, "name", None)) if category else None
            names.append(f"{label or 'بدون فئة'} ({count})")
        if names:
            facts.append(("أكثر الفئات منتجات", "، ".join(names)))
    except Exception:
        logger.debug("Tenant learning category query failed", exc_info=True)
    return facts


def _customer_facts(tenant_id: int) -> list[tuple[str, str]]:
    from models import Customer, Supplier

    return [
        ("عدد العملاء", str(_count(tenant_query(Customer)))),
        ("عدد الموردين", str(_count(tenant_query(Supplier)))),
    ]


def _structure_facts(tenant_id: int) -> list[tuple[str, str]]:
    from models import Branch, Warehouse

    return [
        ("عدد الفروع", str(_count(tenant_query(Branch)))),
        ("عدد المستودعات", str(_count(tenant_query(Warehouse)))),
    ]


def _best_sellers(tenant_id: int) -> list[tuple[str, str]]:
    from sqlalchemy import func

    from models import Product, Sale, SaleLine

    try:
        rows = (
            tenant_query(SaleLine)
            .join(Sale, Sale.id == SaleLine.sale_id)
            .filter(Sale.status == "confirmed")
            .with_entities(SaleLine.product_id, func.sum(SaleLine.quantity))
            .group_by(SaleLine.product_id)
            .order_by(func.sum(SaleLine.quantity).desc())
            .limit(5)
            .all()
        )
    except Exception:
        logger.debug("Tenant learning best-seller query failed", exc_info=True)
        return []
    names = []
    for product_id, quantity in rows:
        product = db.session.get(Product, product_id) if product_id else None
        if product is not None:
            names.append(f"{product.name_ar or product.name} ({quantity:g})")
    return [("أكثر المنتجات مبيعاً", "، ".join(names))] if names else []


def learn_from_tenant_data(tenant_id: int) -> dict:
    """Store aggregate facts about one tenant; returns a small report."""
    tenant_id = int(tenant_id)
    written = 0
    skipped = 0
    for collector in (_product_facts, _customer_facts, _structure_facts, _best_sellers):
        for label, value in collector(tenant_id):
            if written >= MAX_TENANT_MEMORIES:
                skipped += 1
                continue
            if _upsert(label, value, tenant_id):
                written += 1
            else:
                skipped += 1
    logger.info("Tenant learning: %s facts written for tenant %s", written, tenant_id)
    return {"tenant_id": tenant_id, "written": written, "skipped": skipped}
