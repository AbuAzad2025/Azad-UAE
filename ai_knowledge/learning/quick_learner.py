"""
🧠 Quick Learner - المتعلم السريع
الآن يستخدم قاعدة البيانات بدلاً من ملف JSON.
"""

import difflib
import logging
from datetime import UTC

logger = logging.getLogger(__name__)


class QuickLearner:
    def __init__(self):
        pass

    @staticmethod
    def learn(
        question: str,
        answer: str,
        category: str = "general",
        tenant_id: int | None = None,
    ):
        """تعلم معلومة جديدة وحفظها في قاعدة البيانات."""
        from extensions import db
        from models.ai import AiMemory

        existing = AiMemory.query.filter_by(key=question.strip().lower(), tenant_id=tenant_id).first()
        if existing:
            existing.value = answer
            existing.category = category
            existing.confidence = 1.0
            existing.source = "quick_learner"
        else:
            mem = AiMemory(
                key=question.strip().lower(),
                value=answer,
                category=category,
                tenant_id=tenant_id,
                confidence=1.0,
                source="quick_learner",
                is_active=True,
            )
            db.session.add(mem)
        db.session.flush()
        return True

    def get_answer(self, question: str, tenant_id: int | None = None) -> str | None:
        """البحث عن إجابة — مطابقة تامة ثم جزئية ثم ضبابية، كلها داخل نطاق المستأجر.

        When ``tenant_id`` is given, only that tenant's rows are considered —
        global (NULL-tenant) rows are never returned to a tenanted caller.
        Callers without a tenant (system seeding) keep the legacy scope.
        """
        from models.ai import AiMemory

        key = question.strip().lower()
        query = AiMemory.query.filter_by(is_active=True)
        if tenant_id is not None:
            query = query.filter(AiMemory.tenant_id == tenant_id)
        rows = query.all()
        for row in rows:
            if row.key == key:
                self._bump_access(row)
                return row.value
        ordered = sorted(rows, key=lambda row: len(row.key or ""), reverse=True)
        for row in ordered:
            candidate = row.key or ""
            if candidate and candidate != key and (candidate in key or key in candidate):
                self._bump_access(row)
                return row.value
        similar = self._vector_match(key, rows)
        if similar is not None:
            self._bump_access(similar)
            return similar.value
        if ordered:
            keys = [row.key for row in ordered if row.key]
            close = difflib.get_close_matches(key, keys, n=1, cutoff=0.6)
            if close:
                for row in ordered:
                    if row.key == close[0]:
                        self._bump_access(row)
                        return row.value
        return None

    @property
    def knowledge_base(self):
        """Backward compatibility: provide dict-like access for trainer.get_stats()."""
        return {}

    VECTOR_MAX_ROWS = 300
    VECTOR_TEXT_LIMIT = 600
    # Measured on Arabic examples: related questions score 0.22-0.33 with
    # char n-grams while unrelated ones stay under 0.05.
    VECTOR_MIN_SCORE = 0.15

    @staticmethod
    def _vector_match(question, rows):
        """Closest memory by TF-IDF cosine similarity - local, no model download.

        Exact and partial matching stay first; this pass is what lets a
        re-worded question still find the right memory. scikit-learn and numpy
        are already dependencies, so no external embedding provider is needed;
        when they are unavailable the caller keeps its fuzzy fallback.
        """
        if not question or not rows:
            return None
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer
            from sklearn.metrics.pairwise import cosine_similarity
        except Exception:
            logger.debug("Vector matching unavailable", exc_info=True)
            return None
        candidates = rows[: QuickLearner.VECTOR_MAX_ROWS]
        corpus = [question] + [
            ((row.key or "") + " " + (row.value or ""))[: QuickLearner.VECTOR_TEXT_LIMIT] for row in candidates
        ]
        try:
            # Character n-grams: Arabic morphology (ال-, prefixes, suffixes)
            # breaks word-level overlap - "فاتورة" vs "المبيعات" share no word
            # but share enough character grams to rank correctly.
            matrix = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), sublinear_tf=True).fit_transform(
                corpus
            )
        except ValueError:
            return None
        scores = cosine_similarity(matrix[0:1], matrix[1:]).ravel()
        if not scores.size:
            return None
        best = int(scores.argmax())
        if float(scores[best]) < QuickLearner.VECTOR_MIN_SCORE:
            return None
        return candidates[best]

    @staticmethod
    def _bump_access(row):
        from extensions import db

        row.access_count = (row.access_count or 0) + 1
        from datetime import datetime

        row.last_accessed = datetime.now(UTC)
        db.session.flush()


quick_learner = QuickLearner()
