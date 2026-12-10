"""Unit tests for learning facts about a tenant from its own data."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from services.tenant_learning_service import (
    KEY_PREFIX,
    MAX_TENANT_MEMORIES,
    SOURCE,
    _upsert,
    learn_from_tenant_data,
    learn_from_web,
)


def _query(first=None, count=0):
    query = MagicMock()
    query.filter.return_value = query
    query.first.return_value = first
    query.count.return_value = count
    return query


class TestUpsert:
    def test_creates_a_tenant_memory(self):
        memory_cls = MagicMock()
        with (
            patch("services.tenant_learning_service.tenant_query", return_value=_query(None)),
            patch("services.tenant_learning_service.AiMemory", memory_cls),
            patch("services.tenant_learning_service.db"),
        ):
            assert _upsert("عدد الفروع", "2", 7) is True
        kwargs = memory_cls.call_args.kwargs
        assert kwargs["tenant_id"] == 7
        assert kwargs["source"] == SOURCE
        assert kwargs["key"] == KEY_PREFIX + "عدد الفروع"

    def test_never_overwrites_another_source(self):
        existing = MagicMock(source="owner_training", value="يدوي")
        with (
            patch("services.tenant_learning_service.tenant_query", return_value=_query(existing)),
            patch("services.tenant_learning_service.AiMemory") as memory_cls,
        ):
            assert _upsert("عدد الفروع", "2", 7) is False
        memory_cls.assert_not_called()
        assert existing.value == "يدوي"

    def test_refreshes_its_own_earlier_fact(self):
        existing = MagicMock(source=SOURCE, value="1")
        with (
            patch("services.tenant_learning_service.tenant_query", return_value=_query(existing)),
            patch("services.tenant_learning_service.AiMemory") as memory_cls,
            patch("services.tenant_learning_service.db"),
        ):
            assert _upsert("عدد الفروع", "2", 7) is True
        memory_cls.assert_not_called()
        assert existing.value == "2"


class TestLearnFromWeb:
    def _response(self, status=200, payload=None):
        response = MagicMock(status_code=status)
        response.json.return_value = payload if payload is not None else {"extract": "ملخص طويل بما يكفي ليُخزَّن كمعرفة من الإنترنت."}
        return response

    def test_stores_the_summary_as_a_tenant_memory(self):
        with (
            patch("requests.get", return_value=self._response()),
            patch("services.tenant_learning_service.tenant_query", return_value=_query(None)),
            patch("services.tenant_learning_service.AiMemory") as memory_cls,
            patch("services.tenant_learning_service.db"),
        ):
            result = learn_from_web("إدارة المخزون", 4)
        assert result["ok"] is True
        kwargs = memory_cls.call_args.kwargs
        assert kwargs["tenant_id"] == 4
        assert kwargs["source"] == "web_learning"

    def test_empty_topic_is_refused_without_a_request(self):
        with patch("requests.get") as get:
            assert learn_from_web("   ", 4) == {"ok": False, "error": "empty_topic"}
        get.assert_not_called()

    def test_network_failure_is_reported(self):
        with patch("requests.get", side_effect=OSError("offline")):
            assert learn_from_web("موضوع", 4)["error"] == "network"

    def test_http_error_is_reported(self):
        with patch("requests.get", return_value=self._response(status=404, payload={})):
            assert learn_from_web("موضوع", 4)["error"] == "status_404"

    def test_short_extract_is_refused(self):
        with patch("requests.get", return_value=self._response(payload={"extract": "قصير"})):
            assert learn_from_web("موضوع", 4)["error"] == "empty_extract"


class TestLearnFromTenantData:
    def test_writes_bounded_facts_for_the_tenant(self):
        stored = []

        def fake_upsert(label, value, tenant_id):
            stored.append((label, tenant_id))
            return True

        with (
            patch("services.tenant_learning_service._product_facts", return_value=[("عدد المنتجات النشطة", "3")]),
            patch("services.tenant_learning_service._customer_facts", return_value=[("عدد العملاء", "4")]),
            patch("services.tenant_learning_service._structure_facts", return_value=[("عدد الفروع", "1")]),
            patch("services.tenant_learning_service._best_sellers", return_value=[]),
            patch("services.tenant_learning_service._upsert", side_effect=fake_upsert),
        ):
            result = learn_from_tenant_data(9)

        assert result == {"tenant_id": 9, "written": 3, "skipped": 0}
        assert {tid for _, tid in stored} == {9}

    def test_caps_the_number_of_facts(self):
        many = [(f"fact-{i}", "v") for i in range(MAX_TENANT_MEMORIES + 5)]
        with (
            patch("services.tenant_learning_service._product_facts", return_value=many),
            patch("services.tenant_learning_service._customer_facts", return_value=[]),
            patch("services.tenant_learning_service._structure_facts", return_value=[]),
            patch("services.tenant_learning_service._best_sellers", return_value=[]),
            patch("services.tenant_learning_service._upsert", return_value=True),
        ):
            result = learn_from_tenant_data(1)

        assert result["written"] == MAX_TENANT_MEMORIES
        assert result["skipped"] == 5
