"""Vector retrieval in QuickLearner: a re-worded question still finds its memory."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ai_knowledge.learning.quick_learner import QuickLearner


def _row(key, value, row_id=1):
    return SimpleNamespace(
        id=row_id,
        key=key,
        value=value,
        access_count=0,
        last_accessed=None,
    )


def _query(rows):
    query = MagicMock()
    query.filter_by.return_value = query
    query.filter.return_value = query
    query.all.return_value = rows
    return query


def _ask(rows, question):
    with (
        patch("models.ai.AiMemory.query", _query(rows)),
        patch("extensions.db"),
    ):
        return QuickLearner().get_answer(question, tenant_id=1)


class TestVectorMatch:
    def test_a_reworded_question_finds_the_memory(self):
        rows = [
            _row("فاتورة المبيعات", "تُطبع من صفحة المبيعات زر الطباعة.", 1),
            _row("إعدادات الضريبة", "نسبة الضريبة تتبع دولة الشركة المعيارية.", 2),
        ]

        answer = _ask(rows, "كيف أطبع فاتورة بيع؟")

        assert answer == "تُطبع من صفحة المبيعات زر الطباعة."

    def test_exact_match_still_wins_first(self):
        rows = [
            _row("فتح الصندوق", "قيمة الصندوق القديمة.", 1),
            _row("صندوق", "القيمة الدقيقة للمفتاح المطابق.", 2),
        ]

        assert _ask(rows, "صندوق") == "القيمة الدقيقة للمفتاح المطابق."

    def test_unrelated_question_returns_none(self):
        rows = [_row("فاتورة المبيعات", "تُطبع من صفحة المبيعات.", 1)]

        assert _ask(rows, "ما الطقس اليوم؟") is None

    def test_no_rows_returns_none(self):
        assert _ask([], "أي سؤال") is None

    def test_missing_sklearn_keeps_the_fallback_quiet(self):
        rows = [_row("فاتورة المبيعات", "تُطبع من صفحة المبيعات.", 1)]
        with patch.dict("sys.modules", {"sklearn": None, "sklearn.feature_extraction": None, "sklearn.feature_extraction.text": None, "sklearn.metrics": None, "sklearn.metrics.pairwise": None}):
            assert QuickLearner._vector_match("سؤال مختلف تماماً", rows) is None
