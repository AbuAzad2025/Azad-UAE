"""Consolidated module: knowledge_base.py

This module no longer carries its own copy of the knowledge data. The live
sources live under ``ai_knowledge.knowledge.*``; this module re-exports their
public (and selected private) names so every historical import path keeps
working while there is a single source of truth.
"""

import logging

from ai_knowledge.knowledge import (
    automotive_ecu_knowledge as _automotive_ecu_knowledge,
)
from ai_knowledge.knowledge import (
    company_info as _company_info,
)
from ai_knowledge.knowledge import (
    customs as _customs,
)
from ai_knowledge.knowledge import (
    parts_knowledge as _parts_knowledge,
)
from ai_knowledge.knowledge import (
    system_knowledge as _system_knowledge,
)
from ai_knowledge.knowledge import (
    tax_customs_knowledge as _tax_customs_knowledge,
)
from ai_knowledge.knowledge.automotive_ecu_knowledge import (
    AutomotiveECUKnowledge,  # noqa: F401
    get_automotive_ecu_knowledge,  # noqa: F401
)
from ai_knowledge.knowledge.company_info import (
    COMPANY_INFO,  # noqa: F401
    get_welcome_message,  # noqa: F401
)
from ai_knowledge.knowledge.customs import (
    CUSTOMS_CLEARANCE,  # noqa: F401
    get_customs_advice,  # noqa: F401
)
from ai_knowledge.knowledge.parts_knowledge import (
    AUTO_PARTS_CATEGORIES,  # noqa: F401
    get_compatible_parts,  # noqa: F401
    get_part_info,  # noqa: F401
    search_parts,  # noqa: F401
)
from ai_knowledge.knowledge.system_knowledge import (
    ALL_MODULES,  # noqa: F401
    get_module_help,  # noqa: F401
    search_knowledge,  # noqa: F401
)
from ai_knowledge.knowledge.tax_customs_knowledge import (
    CUSTOMS_UAE,  # noqa: F401
    get_customs_info,  # noqa: F401
    get_tax_info,  # noqa: F401
)

logger = logging.getLogger(__name__)

# Re-export every name from the live knowledge modules so this module stays a
# transparent alias. Underscore-prefixed implementation details that callers or
# tests reference (e.g. the ECU singleton) are included as well.
for _mod in (
    _company_info,
    _customs,
    _tax_customs_knowledge,
    _parts_knowledge,
    _automotive_ecu_knowledge,
    _system_knowledge,
):
    for _name, _value in vars(_mod).items():
        if not _name.startswith("__"):
            globals()[_name] = _value

__all__ = sorted(n for n in globals() if not n.startswith("__") and n not in {"logger", "os", "logging"})
