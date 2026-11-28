from models.enums import RETIRED_PERMISSION_CODES, RoleEnum

CUSTOMER_TYPES = [
    ("regular", {"ar": "عادي", "en": "Regular"}),
    ("merchant", {"ar": "تاجر", "en": "Merchant"}),
    ("partner", {"ar": "شريك", "en": "Partner"}),
]

CUSTOMER_CLASSIFICATIONS = [
    ("vip", {"ar": "VIP - عميل مميز", "en": "VIP", "threshold": 100000}),
    ("premium", {"ar": "ممتاز", "en": "Premium", "threshold": 50000}),
    ("regular", {"ar": "عادي", "en": "Regular", "threshold": 0}),
    ("inactive", {"ar": "غير نشط", "en": "Inactive", "threshold": 0}),
]

PAYMENT_METHODS = [
    ("cash", {"ar": "نقدي", "en": "Cash"}),
    ("card", {"ar": "بطاقة", "en": "Card"}),
    ("bank_transfer", {"ar": "تحويل بنكي", "en": "Bank Transfer"}),
    ("cheque", {"ar": "شيك", "en": "Cheque"}),
    ("e_wallet", {"ar": "محفظة إلكترونية", "en": "E-Wallet"}),
]

PAYMENT_STATUSES = [
    ("paid", {"ar": "مدفوع", "en": "Paid"}),
    ("partial", {"ar": "جزئي", "en": "Partial"}),
    ("unpaid", {"ar": "غير مدفوع", "en": "Unpaid"}),
]

SALE_STATUSES = [
    ("confirmed", {"ar": "مؤكدة", "en": "Confirmed"}),
    ("cancelled", {"ar": "ملغاة", "en": "Cancelled"}),
]

PURCHASE_STATUSES = [
    ("confirmed", {"ar": "مؤكدة", "en": "Confirmed"}),
    ("cancelled", {"ar": "ملغاة", "en": "Cancelled"}),
]

EXPENSE_STATUSES = [
    ("confirmed", {"ar": "مؤكدة", "en": "Confirmed"}),
    ("cancelled", {"ar": "ملغاة", "en": "Cancelled"}),
]

STOCK_MOVEMENT_TYPES = [
    ("purchase", {"ar": "شراء", "en": "Purchase"}),
    ("sale", {"ar": "بيع", "en": "Sale"}),
    ("adjustment", {"ar": "تسوية", "en": "Adjustment"}),
    ("return", {"ar": "إرجاع", "en": "Return"}),
    ("damage", {"ar": "تالف", "en": "Damage"}),
    # The maintenance module issues spare parts from the maintenance
    # warehouse and takes them back on a return. They are their own movement
    # types so the inventory report can separate them from trading stock.
    ("maintenance", {"ar": "صرف صيانة", "en": "Maintenance Issue"}),
    ("maintenance_return", {"ar": "إرجاع صيانة", "en": "Maintenance Return"}),
]

USER_ROLES = [
    ("owner", {"ar": "المالك", "en": "Owner"}),
    ("super_admin", {"ar": "مدير عام", "en": "Super Admin"}),
    ("manager", {"ar": "مدير الشركة", "en": "Manager"}),
    ("branch_manager", {"ar": "مدير الفرع", "en": "Branch Manager"}),
    ("accountant", {"ar": "محاسب", "en": "Accountant"}),
    ("seller", {"ar": "بائع", "en": "Seller"}),
    ("developer", {"ar": "مطوّر", "en": "Developer"}),
]

CURRENCIES = [
    ("ILS", {"ar": "شيكل فلسطيني", "en": "Palestinian Shekel", "symbol": "₪"}),
    ("JOD", {"ar": "دينار أردني", "en": "Jordanian Dinar", "symbol": "د.أ"}),
    ("USD", {"ar": "دولار أمريكي", "en": "US Dollar", "symbol": "$"}),
    ("AED", {"ar": "درهم إماراتي", "en": "UAE Dirham", "symbol": "د.إ"}),
    ("EUR", {"ar": "يورو", "en": "Euro", "symbol": "€"}),
    ("GBP", {"ar": "جنيه إسترليني", "en": "British Pound", "symbol": "£"}),
    ("SAR", {"ar": "ريال سعودي", "en": "Saudi Riyal", "symbol": "ر.س"}),
    ("KWD", {"ar": "دينار كويتي", "en": "Kuwaiti Dinar", "symbol": "د.ك"}),
    ("QAR", {"ar": "ريال قطري", "en": "Qatari Riyal", "symbol": "ر.ق"}),
    ("OMR", {"ar": "ريال عماني", "en": "Omani Riyal", "symbol": "ر.ع"}),
    ("BHD", {"ar": "دينار بحريني", "en": "Bahraini Dinar", "symbol": "د.ب"}),
]

PRODUCT_UNITS = [
    ("piece", {"ar": "قطعة", "en": "Piece"}),
    ("kg", {"ar": "كيلوجرام", "en": "Kilogram"}),
    ("liter", {"ar": "لتر", "en": "Liter"}),
    ("meter", {"ar": "متر", "en": "Meter"}),
    ("box", {"ar": "صندوق", "en": "Box"}),
    ("set", {"ar": "مجموعة", "en": "Set"}),
]

COUNTRIES = [
    ("PS", {"ar": "فلسطين", "en": "Palestine"}),
    ("JO", {"ar": "الأردن", "en": "Jordan"}),
    ("IL", {"ar": "إسرائيل", "en": "Israel"}),
    ("AE", {"ar": "الإمارات", "en": "UAE"}),
    ("SA", {"ar": "السعودية", "en": "Saudi Arabia"}),
    ("DE", {"ar": "ألمانيا", "en": "Germany"}),
    ("JP", {"ar": "اليابان", "en": "Japan"}),
    ("US", {"ar": "أمريكا", "en": "USA"}),
    ("KR", {"ar": "كوريا", "en": "South Korea"}),
    ("CN", {"ar": "الصين", "en": "China"}),
    ("IT", {"ar": "إيطاليا", "en": "Italy"}),
    ("FR", {"ar": "فرنسا", "en": "France"}),
    ("GB", {"ar": "بريطانيا", "en": "United Kingdom"}),
]

# مصدر واحد لرموز الصلاحيات (Backend + Frontend)
PERMISSION_CODES = [
    "manage_sales",
    "manage_purchases",
    "manage_products",
    "manage_customers",
    "manage_suppliers",
    "manage_payments",
    "manage_expenses",
    "view_reports",
    "view_costs",
    "manage_warehouse",
    "manage_store",
    "view_ledger",
    "manage_ledger",
    "budget:create",
    "budget:approve",
    "admin",
    "manage_users",
    "manage_backups",
    "manage_settings",
    "manage_approvals",
    "manage_payroll",
    "crm.view",
    "crm.manage",
    "support.view",
    "support.manage",
    "project.view",
    "project.manage",
    "hr.view",
    "hr.manage",
    "marketing.manage",
    "printing.print",
    "printing.settings",
    "view_kds",
    "override_sale_price",
    "pos_void_line",
    "pos_discount_override",
    "pos_no_sale_drawer",
    "pos_pay_in_out",
    "pos_authorize_override",
    "pos_view_expected",
    "pos_return",
    # The next ten gate 34 routes and were never registered here. A
    # @permission_required code that is not in this tuple can never be granted
    # to a role, because the seeder builds the permissions table from it - so
    # every route below was unreachable for every user, including the owner
    # when they were not the platform owner. Found by auditing the routes
    # against this tuple rather than by reading them; see
    # tests/unit/routes/test_permission_codes_are_seeded.py, which now fails if
    # a route asks for a code that is missing again.
    "view_products",
    "view_customers",
    "view_purchases",
    "assets:view",
    "assets:manage",
    "assets:depreciate",
    "grn:manage",
    "purchase_req:create",
    "purchase_req:approve",
    "hr:leave_manage",
    "view_maintenance",
    "manage_maintenance",
    "maintenance_receive",
    "maintenance_work",
    "maintenance_close",
    "maintenance_discount",
    "maintenance_override_discount",
]

# Retired codes are still seeded (old audit rows and historical roles resolve
# by code), but the owner role form never offers them to new roles.
ACTIVE_PERMISSION_CODES = [code for code in PERMISSION_CODES if code not in RETIRED_PERMISSION_CODES]

# --- Unified Enums (canonical values only) ---
SALE_PAYMENT_STATUSES = ("paid", "partial", "unpaid")
SALE_SOURCES = ("internal", "online_store")
CHEQUE_STATUSES = (
    "pending",
    "deposited",
    "cleared",
    "bounced",
    "cancelled",
    "under_collection",
)
PAYMENT_TYPES = (
    "sale_payment",
    "supplier_payment",
    "bill_payment",
    "refund",
    "customer_payment",
    "manual",
    "prepayment",
)
RECEIPT_SOURCE_TYPES = ("sale", "manual", "refund", "adjustment", "other")
PAYMENT_METHOD_CODES = ("cash", "card", "bank_transfer", "cheque", "e_wallet")
PAYMENT_METHOD_ALIASES = {
    "bank": "bank_transfer",
}
DIRECTION_VALUES = ("incoming", "outgoing")


ROLE_LEVELS = {
    RoleEnum.VIEWER.value: 5,
    RoleEnum.CASHIER.value: 8,
    RoleEnum.KITCHEN.value: 8,
    RoleEnum.MAINTENANCE_CASHIER.value: 8,
    RoleEnum.SELLER.value: 10,
    RoleEnum.INVENTORY.value: 10,
    RoleEnum.MAINTENANCE_RECEPTION.value: 10,
    RoleEnum.MAINTENANCE_ENGINEER.value: 12,
    RoleEnum.ACCOUNTANT.value: 15,
    RoleEnum.MAINTENANCE_CLOSER.value: 15,
    RoleEnum.MAINTENANCE_DISCOUNT.value: 15,
    RoleEnum.BRANCH_MANAGER.value: 20,
    RoleEnum.MAINTENANCE_SETTINGS.value: 20,
    RoleEnum.MANAGER.value: 25,
    RoleEnum.SUPER_ADMIN.value: 90,
    RoleEnum.DEVELOPER.value: 95,
    RoleEnum.OWNER.value: 100,
}

# Complete category metadata for every seeded permission code. A code missing
# here used to land in the generic "admin" bucket on the owner role page, which
# made POS, maintenance and reporting permissions indistinguishable.
PERMISSION_CATEGORIES: dict[str, str] = {
    "manage_sales": "sales",
    "manage_purchases": "purchases",
    "view_purchases": "purchases",
    "grn:manage": "purchases",
    "purchase_req:create": "purchases",
    "purchase_req:approve": "purchases",
    "manage_products": "products",
    "view_products": "products",
    "manage_customers": "customers",
    "view_customers": "customers",
    "manage_suppliers": "suppliers",
    "manage_payments": "finance",
    "manage_expenses": "finance",
    "budget:create": "budget",
    "budget:approve": "budget",
    "view_reports": "reports",
    "view_costs": "reports",
    "view_ledger": "ledger",
    "manage_ledger": "ledger",
    "manage_warehouse": "warehouse",
    "manage_store": "store",
    "admin": "admin",
    "manage_users": "admin",
    "manage_backups": "admin",
    "manage_settings": "admin",
    "manage_approvals": "admin",
    "manage_payroll": "admin",
    "crm.view": "crm",
    "crm.manage": "crm",
    "support.view": "support",
    "support.manage": "support",
    "project.view": "projects",
    "project.manage": "projects",
    "hr.view": "hr",
    "hr.manage": "hr",
    "hr:leave_manage": "hr",
    "marketing.manage": "marketing",
    "printing.print": "printing",
    "printing.settings": "printing",
    "view_kds": "pos",
    "override_sale_price": "pos",
    "pos_void_line": "pos",
    "pos_discount_override": "pos",
    "pos_no_sale_drawer": "pos",
    "pos_pay_in_out": "pos",
    "pos_authorize_override": "pos",
    "pos_view_expected": "pos",
    "pos_return": "pos",
    "assets:view": "assets",
    "assets:manage": "assets",
    "assets:depreciate": "assets",
    "view_maintenance": "maintenance",
    "manage_maintenance": "maintenance",
    "maintenance_receive": "maintenance",
    "maintenance_work": "maintenance",
    "maintenance_close": "maintenance",
    "maintenance_discount": "maintenance",
    "maintenance_override_discount": "maintenance",
}

# Backwards-compatible alias used by the seeder and the owner role form.
CATEGORY_MAP = PERMISSION_CATEGORIES

# Mapping from permission code to the tenant feature flag that gates it.
# A permission with no entry (or None) is always available; a permission
# whose feature is disabled is neither granted nor visible, so a tenant
# that does not own the maintenance module never sees a maintenance role.
PERMISSION_FEATURE_MAP: dict[str, str | None] = {
    "manage_store": "enable_store",
    "override_sale_price": "enable_pos",
    "pos_void_line": "enable_pos",
    "pos_discount_override": "enable_pos",
    "pos_no_sale_drawer": "enable_pos",
    "pos_pay_in_out": "enable_pos",
    "pos_authorize_override": "enable_pos",
    "pos_view_expected": "enable_pos",
    "pos_return": "enable_pos",
    "view_kds": "enable_pos",
    "hr.view": "enable_payroll",
    "hr.manage": "enable_payroll",
    "hr:leave_manage": "enable_payroll",
    "manage_payroll": "enable_payroll",
    "assets:view": "enable_fixed_assets",
    "assets:manage": "enable_fixed_assets",
    "assets:depreciate": "enable_fixed_assets",
    "grn:manage": "enable_shipments",
    "manage_expenses": "enable_expenses",
    "view_ledger": "enable_gl",
    "manage_ledger": "enable_gl",
    "view_reports": "enable_reports",
    "view_costs": "enable_reports",
    # CRM, support, projects and marketing have no feature flag of their own
    # yet, so their permissions are always available. When a flag is added
    # for one of them, list it here so the roles follow.
    "view_maintenance": "enable_maintenance",
    "manage_maintenance": "enable_maintenance",
    "maintenance_receive": "enable_maintenance",
    "maintenance_work": "enable_maintenance",
    "maintenance_close": "enable_maintenance",
    "maintenance_discount": "enable_maintenance",
    "maintenance_override_discount": "enable_maintenance",
}

PERMISSIONS = {
    "manage_sales": {"ar": "إدارة المبيعات", "en": "Manage Sales"},
    "manage_purchases": {"ar": "إدارة المشتريات", "en": "Manage Purchases"},
    "manage_products": {"ar": "إدارة المنتجات", "en": "Manage Products"},
    "manage_customers": {"ar": "إدارة العملاء", "en": "Manage Customers"},
    "manage_suppliers": {"ar": "إدارة الموردين", "en": "Manage Suppliers"},
    "manage_payments": {"ar": "إدارة المدفوعات", "en": "Manage Payments"},
    "manage_expenses": {"ar": "إدارة المصروفات", "en": "Manage Expenses"},
    "view_reports": {"ar": "عرض التقارير", "en": "View Reports"},
    "view_costs": {"ar": "عرض التكاليف", "en": "View Costs"},
    "manage_warehouse": {"ar": "إدارة المستودعات", "en": "Manage Warehouse"},
    "manage_store": {"ar": "إدارة المتجر الإلكتروني", "en": "Manage Online Store"},
    "view_ledger": {"ar": "عرض دفتر الأستاذ", "en": "View Ledger"},
    "manage_ledger": {"ar": "إدارة دفتر الأستاذ", "en": "Manage Ledger"},
    # Budget permissions. routes/budget.py gates create/edit/delete behind
    # "budget:create" and approve/activate/close behind "budget:approve", but
    # neither code was ever listed here, so no Permission row was created for
    # them and no user could satisfy those guards. Every budget route - create,
    # edit, approve, activate, close, delete, variance - answered 403 for
    # everyone, including platform owners on a company tenant. Seeding them keeps
    # create and approve as separate authorities, which is the point of having
    # two codes rather than reusing manage_ledger for both.
    "budget:create": {"ar": "إنشاء الميزانيات", "en": "Create Budgets"},
    "budget:approve": {"ar": "اعتماد الميزانيات", "en": "Approve Budgets"},
    "admin": {"ar": "لوحة التحكم الإدارية", "en": "Admin Dashboard"},
    "manage_users": {"ar": "إدارة المستخدمين", "en": "Manage Users"},
    "manage_backups": {"ar": "إدارة النسخ الاحتياطي", "en": "Manage Backups"},
    "manage_settings": {"ar": "إدارة إعدادات الشركة", "en": "Manage Company Settings"},
    "manage_approvals": {"ar": "إدارة الموافقات", "en": "Manage Approvals"},
    "manage_payroll": {"ar": "إدارة الرواتب", "en": "Manage Payroll"},
    "crm.view": {"ar": "عرض CRM", "en": "View CRM"},
    "crm.manage": {"ar": "إدارة CRM", "en": "Manage CRM"},
    "support.view": {"ar": "عرض الدعم الفني", "en": "View Support"},
    "support.manage": {"ar": "إدارة الدعم الفني", "en": "Manage Support"},
    "project.view": {"ar": "عرض المشاريع", "en": "View Projects"},
    "project.manage": {"ar": "إدارة المشاريع", "en": "Manage Projects"},
    "hr.view": {"ar": "عرض الموارد البشرية", "en": "View HR"},
    "hr.manage": {"ar": "إدارة الموارد البشرية", "en": "Manage HR"},
    "marketing.manage": {"ar": "إدارة التسويق", "en": "Manage Marketing"},
    "printing.print": {"ar": "طباعة المستندات", "en": "Print Documents"},
    "printing.settings": {"ar": "إعدادات الطباعة", "en": "Print Settings"},
    "view_kds": {"ar": "عرض شاشة المطبخ (KDS)", "en": "View Kitchen Display"},
    "override_sale_price": {"ar": "تجاوز سعر البيع", "en": "Override Sale Price"},
    "pos_void_line": {"ar": "إلغاء صنف في نقطة البيع", "en": "POS Void Line"},
    "pos_discount_override": {"ar": "تجاوز حدود الخصم في نقطة البيع", "en": "POS Discount Override"},
    "pos_no_sale_drawer": {"ar": "فتح درج النقد بدون بيع", "en": "POS No-Sale Drawer Open"},
    "pos_pay_in_out": {"ar": "إيداع/سحب نقد من الدرج", "en": "POS Cash Pay-in / Pay-out"},
    "pos_authorize_override": {"ar": "تفويض تجاوزات نقطة البيع (مشرف)", "en": "POS Authorize Overrides (Supervisor)"},
    "pos_view_expected": {"ar": "عرض الرصيد المتوقع لجلسات نقطة البيع", "en": "POS View Expected Balance"},
    "pos_return": {"ar": "معالجة المرتجعات في نقطة البيع", "en": "POS Process Returns"},
    # Same defect as budget:create above, found again and wider - ten codes
    # gating 34 routes across /assets, /purchases/grn, /purchases/requisitions,
    # /hr/overtime, /hr/leave-ledger, two product label routes and eight AI
    # routes. Every one of them answered 403 for everybody, including a
    # company admin, because a code absent from this tuple is never seeded and
    # so can never be granted to a role.
    "view_products": {"ar": "عرض المنتجات", "en": "View Products"},
    "view_customers": {"ar": "عرض العملاء", "en": "View Customers"},
    "view_purchases": {"ar": "عرض المشتريات", "en": "View Purchases"},
    "assets:view": {"ar": "عرض الأصول", "en": "View Assets"},
    "assets:manage": {"ar": "إدارة الأصول", "en": "Manage Assets"},
    "assets:depreciate": {"ar": "إهلاك الأصول", "en": "Depreciate Assets"},
    "grn:manage": {"ar": "إدارة إشعارات الاستلام", "en": "Manage GRNs"},
    "purchase_req:create": {"ar": "إنشاء طلبات الشراء", "en": "Create Purchase Requisitions"},
    "purchase_req:approve": {"ar": "اعتماد طلبات الشراء", "en": "Approve Purchase Requisitions"},
    "hr:leave_manage": {"ar": "إدارة سجل الإجازات", "en": "Manage Leave Ledger"},
    "view_maintenance": {"ar": "عرض الصيانة", "en": "View Maintenance"},
    "manage_maintenance": {"ar": "إدارة الصيانة", "en": "Manage Maintenance"},
    "maintenance_receive": {"ar": "استلام أجهزة الصيانة", "en": "Receive Maintenance Devices"},
    "maintenance_work": {"ar": "تنفيذ أعمال الصيانة", "en": "Perform Maintenance Work"},
    "maintenance_close": {"ar": "إغلاق وقبض الصيانة", "en": "Close and Collect Maintenance"},
    "maintenance_discount": {"ar": "تطبيق خصم الصيانة", "en": "Apply Maintenance Discounts"},
    "maintenance_override_discount": {"ar": "تجاوز حد خصم الصيانة", "en": "Override Maintenance Discount Limit"},
}
