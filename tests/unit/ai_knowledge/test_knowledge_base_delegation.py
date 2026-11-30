"""Drift guard: ``ai_knowledge.knowledge_base`` must delegate to ``ai_knowledge.knowledge.*``."""

from __future__ import annotations

import ai_knowledge.knowledge.automotive_ecu_knowledge as ecu_mod
import ai_knowledge.knowledge.company_info as company_mod
import ai_knowledge.knowledge.customs as customs_mod
import ai_knowledge.knowledge.parts_knowledge as parts_mod
import ai_knowledge.knowledge.system_knowledge as system_mod
import ai_knowledge.knowledge.tax_customs_knowledge as tax_mod
import ai_knowledge.knowledge_base as kb

_MODULES = (company_mod, customs_mod, tax_mod, parts_mod, ecu_mod, system_mod)


def test_every_live_name_is_exposed_by_knowledge_base():
    missing = []
    for mod in _MODULES:
        for name in vars(mod):
            if name.startswith("__"):
                continue
            if not hasattr(kb, name):
                missing.append((mod.__name__, name))
    assert missing == [], f"knowledge_base is missing names: {missing}"


def test_delegated_objects_are_identical():
    mismatches = []
    for mod in _MODULES:
        for name in vars(mod):
            if name.startswith("__"):
                continue
            if getattr(kb, name) is not getattr(mod, name):
                mismatches.append((mod.__name__, name))
    assert mismatches == [], f"knowledge_base does not delegate: {mismatches}"
