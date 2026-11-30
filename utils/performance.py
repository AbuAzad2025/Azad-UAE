"""
⚡ تحسينات الأداء - Performance Optimizations
شركة أزاد للأنظمة الذكية

تحسينات:
- Query Optimization
- Caching Strategies
- Database Connection Pooling
- Response Compression
"""

import logging
import time
from functools import wraps

from flask import g

logger = logging.getLogger(__name__)


def measure_time(func):
    """قياس وقت تنفيذ الدالة"""

    @wraps(func)
    def wrapper(*args, **kwargs):
        start = time.time()
        result = func(*args, **kwargs)
        duration = (time.time() - start) * 1000

        if duration > 1000:
            logger.warning(f"⚠️ Slow function: {func.__name__} took {duration:.0f}ms")
        elif duration > 500:
            logger.info(f"⏱️ {func.__name__} took {duration:.0f}ms")

        return result

    return wrapper


def cache_result(timeout=300):
    """تخزين نتيجة الدالة مؤقتاً — scoped to the active tenant and branch.

    This used to build an unsalted ``func:args:kwargs`` key, so two tenants (or
    two branches) calling the same function with the same arguments shared one
    cache entry and could read each other's data. The key now comes from the
    same canonical, fail-closed builder that backs ``cached_query``.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            from extensions import cache
            from utils.cache_decorators import build_cache_key

            cache_key = build_cache_key(func.__name__, args, kwargs)

            try:
                cached = cache.get(cache_key)
            except Exception:
                # A missing/restarting cache backend must never break business
                # code: treat it as a miss and compute from source.
                logger.debug("Cache get failed for %s; treating as miss", cache_key, exc_info=True)
                cached = None
            if cached is not None:
                logger.debug(f"📦 Cache HIT: {func.__name__}")
                return cached

            result = func(*args, **kwargs)

            try:
                cache.set(cache_key, result, timeout=timeout)
            except Exception:
                logger.debug("Cache set failed for %s; returning source result", cache_key, exc_info=True)
            logger.debug(f"💾 Cache SET: {func.__name__}")

            return result

        return wrapper

    return decorator


def optimize_query(query):
    """تحسين الاستعلام"""
    return query


def batch_commit(items, batch_size=100):
    """حفظ دفعات للأداء"""
    from extensions import db

    for i in range(0, len(items), batch_size):
        batch = items[i : i + batch_size]
        db.session.bulk_save_objects(batch)
        db.session.flush()
        logger.info(f"💾 Batch committed: {len(batch)} items")


class PerformanceMonitor:
    """مراقب الأداء"""

    @staticmethod
    def start_request():
        """بداية الطلب"""
        g.start_time = time.time()

    @staticmethod
    def end_request(response):
        """نهاية الطلب"""
        if hasattr(g, "start_time"):
            duration = (time.time() - g.start_time) * 1000

            if duration > 2000:
                logger.warning(f"🐌 Slow request: {duration:.0f}ms")

            response.headers["X-Response-Time"] = f"{duration:.2f}ms"

        return response
