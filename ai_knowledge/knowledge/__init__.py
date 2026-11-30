"""Knowledge bases - re-exported from the individual knowledge modules.

The consolidated ``ai_knowledge.knowledge_base`` module delegates to these
modules (the live originals); this package mirrors the same surface so both
import paths resolve to identical objects.
"""

from ai_knowledge.knowledge.automotive_ecu_knowledge import (
    AutomotiveECUKnowledge,
    _automotive_ecu_instance,
    get_automotive_ecu_knowledge,
)
from ai_knowledge.knowledge.company_info import COMPANY_INFO, get_welcome_message
from ai_knowledge.knowledge.customs import CUSTOMS_CLEARANCE, get_customs_advice
from ai_knowledge.knowledge.parts_knowledge import (
    AUTO_PARTS_CATEGORIES,
    BRANDS_GUIDE,
    COMPATIBILITY_GUIDE,
    DIAGNOSTIC_GUIDE,
    HEAVY_EQUIPMENT_PARTS,
    MAINTENANCE_SCHEDULE,
    PARTS_DATABASE,
    PARTS_QUALITY,
    get_compatible_parts,
    get_part_info,
    search_parts,
)
from ai_knowledge.knowledge.system_knowledge import (
    ALL_MODULES,
    CURRENCY_SYSTEM,
    CUSTOMERS_MODULE,
    FEATURES_GUIDE,
    GL_MODULE,
    KEYBOARD_SHORTCUTS,
    OWNER_MODE,
    PAYMENTS_MODULE,
    PERMISSIONS_SYSTEM,
    PRODUCTS_MODULE,
    REPORTS_MODULE,
    SALES_MODULE,
    SYSTEM_OVERVIEW,
    TROUBLESHOOTING,
    WAREHOUSE_MODULE,
    get_module_help,
    search_knowledge,
)
from ai_knowledge.knowledge.tax_customs_knowledge import (
    CUSTOMS_UAE,
    EXPORT_PROCEDURES,
    IMPORT_PROCEDURES,
    PALESTINE_TAX,
    SAUDI_TAX,
    TAX_CUSTOMS_GUIDE,
    UAE_TAX_SYSTEM,
    get_customs_info,
    get_tax_info,
)

__all__ = [
    "ALL_MODULES",
    "get_module_help",
    "search_knowledge",
    "COMPANY_INFO",
    "get_welcome_message",
    "PARTS_DATABASE",
    "get_part_info",
    "search_parts",
    "get_automotive_ecu_knowledge",
    "TAX_CUSTOMS_GUIDE",
    "get_tax_info",
    "get_customs_info",
    "CUSTOMS_CLEARANCE",
    "get_customs_advice",
    "AutomotiveECUKnowledge",
    "_automotive_ecu_instance",
    "AUTO_PARTS_CATEGORIES",
    "BRANDS_GUIDE",
    "COMPATIBILITY_GUIDE",
    "DIAGNOSTIC_GUIDE",
    "HEAVY_EQUIPMENT_PARTS",
    "MAINTENANCE_SCHEDULE",
    "PARTS_QUALITY",
    "get_compatible_parts",
    "CURRENCY_SYSTEM",
    "CUSTOMERS_MODULE",
    "FEATURES_GUIDE",
    "GL_MODULE",
    "KEYBOARD_SHORTCUTS",
    "OWNER_MODE",
    "PAYMENTS_MODULE",
    "PERMISSIONS_SYSTEM",
    "PRODUCTS_MODULE",
    "REPORTS_MODULE",
    "SALES_MODULE",
    "SYSTEM_OVERVIEW",
    "TROUBLESHOOTING",
    "WAREHOUSE_MODULE",
    "CUSTOMS_UAE",
    "EXPORT_PROCEDURES",
    "IMPORT_PROCEDURES",
    "PALESTINE_TAX",
    "SAUDI_TAX",
    "UAE_TAX_SYSTEM",
]
