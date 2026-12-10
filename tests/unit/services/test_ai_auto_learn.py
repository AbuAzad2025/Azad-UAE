"""Unit tests for the self-learning memory bridge in ai_training_service."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from services.ai_training_service import remember_auto_learned


def _query(first=None):
    query = MagicMock()
    query.filter.return_value = query
    query.first.return_value = first
    return query


class TestRememberAutoLearned:
    def test_stores_a_substantive_answer(self):
        memory_cls = MagicMock()
        memory = MagicMock()
        memory.to_dict.return_value = {"id": 1}
        memory_cls.return_value = memory
        with (
            patch("services.ai_training_service.tenant_query", return_value=_query(None)),
            patch("services.ai_training_service.AiMemory", memory_cls),
            patch("services.ai_training_service.db"),
        ):
            result = remember_auto_learned(
                "كيف أرجع منتجاً؟",
                "افتح صفحة المبيعات واختر المرتجع، ثم أدخل سبب الإرجاع.",
                3,
            )
        assert result == {"id": 1}
        kwargs = memory_cls.call_args.kwargs
        assert kwargs["tenant_id"] == 3
        assert kwargs["source"] == "auto_learned"
        assert kwargs["category"] == "learned"

    @pytest.mark.parametrize(
        ("question", "answer", "tenant_id"),
        [
            ("", "إجابة طويلة بما يكفي لتخزينها كذكرى مفيدة.", 1),
            ("سؤال قصير", "قصير", 1),
            ("سؤال", "لم أفهم سؤالك بشكل كامل. جرّب صياغة أخرى.", 1),
            ("سؤال", "إجابة طويلة بما يكفي لتخزينها كذكرى مفيدة.", 0),
        ],
    )
    def test_rejects_unusable_pairs(self, question, answer, tenant_id):
        memory_cls = MagicMock()
        with (
            patch("services.ai_training_service.tenant_query", return_value=_query(None)),
            patch("services.ai_training_service.AiMemory", memory_cls),
        ):
            assert remember_auto_learned(question, answer, tenant_id) is None
        memory_cls.assert_not_called()

    def test_never_overwrites_an_owner_curated_memory(self):
        existing = MagicMock(source="owner_training")
        with (
            patch("services.ai_training_service.tenant_query", return_value=_query(existing)),
            patch("services.ai_training_service.AiMemory") as memory_cls,
        ):
            assert remember_auto_learned("سؤال", "إجابة طويلة بما يكفي لتخزينها كذكرى.", 1) is None
        memory_cls.assert_not_called()
        assert existing.value != "إجابة طويلة بما يكفي لتخزينها كذكرى."

    def test_refreshes_an_earlier_auto_learned_memory(self):
        existing = MagicMock(source="auto_learned", value="إجابة قديمة طويلة بما يكفي.", confidence=0.6)
        existing.to_dict.return_value = {"id": 5}
        with (
            patch("services.ai_training_service.tenant_query", return_value=_query(existing)),
            patch("services.ai_training_service.AiMemory") as memory_cls,
        ):
            assert remember_auto_learned("سؤال", "إجابة جديدة طويلة بما يكفي للتخزين.", 1) == {"id": 5}
        memory_cls.assert_not_called()
        assert existing.value == "إجابة جديدة طويلة بما يكفي للتخزين."
