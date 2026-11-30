"""Bilingual UI strings for public storefront."""

from flask import session

STRINGS = {
    "home": {"ar": "الرئيسية", "en": "Home"},
    "buy_now": {"ar": "اطلب الآن", "en": "Order now"},
    "select_payment": {"ar": "اختر طريقة الدفع", "en": "Select payment method"},
    "login_success": {"ar": "مرحباً بعودتك!", "en": "Welcome back!"},
    "register_success": {"ar": "تم إنشاء حسابك — يمكنك الشراء الآن", "en": "Account created — you can shop now"},
    "logout_success": {"ar": "تم تسجيل الخروج", "en": "Signed out"},
    "my_account": {"ar": "حسابي", "en": "My account"},
    "order_date": {"ar": "تاريخ الطلب", "en": "Order date"},
    "order_confirmed": {"ar": "مؤكد", "en": "Confirmed"},
    "order_cancelled": {"ar": "ملغى", "en": "Cancelled"},
    "reset_email_sent": {
        "ar": "إذا كان البريد مسجّلاً ستصلك رسالة خلال دقائق.",
        "en": "If the email is registered, you will receive a message shortly.",
    },
    "reset_success": {
        "ar": "تم تحديث كلمة المرور — يمكنك تسجيل الدخول.",
        "en": "Password updated — you can sign in now.",
    },
    "offers": {"ar": "العروض", "en": "Offers"},
    "about_us": {"ar": "من نحن", "en": "About us"},
    "view_all": {"ar": "عرض الكل", "en": "View all"},
    "azad_systems_en": {"ar": "AZAD Smart Systems", "en": "AZAD Smart Systems"},
    "azad_developed_by": {"ar": "من إنتاج شركة ازاد للأنظمة الذكية", "en": "Developed by AZAD Smart Systems"},
    "azad_system_note": {
        "ar": "نظام المتجر الإلكتروني مدعوم بواسطة AZAD Smart Systems",
        "en": "Storefront system powered by AZAD Smart Systems",
    },
    "azad_rights": {
        "ar": "جميع الحقوق محفوظة — نظام المتجر الإلكتروني من إنتاج شركة ازاد للأنظمة الذكية",
        "en": "All rights reserved — Storefront system powered by AZAD Smart Systems",
    },
    "all_rights": {"ar": "جميع الحقوق محفوظة", "en": "All rights reserved"},
    "review_submitted": {
        "ar": "تم إرسال تقييمك وسيظهر بعد المراجعة",
        "en": "Your review has been submitted and will appear after review",
    },
    "order_not_found": {"ar": "الطلب غير موجود", "en": "Order not found"},
    "cart_updated": {"ar": "تم تحديث السلة", "en": "Cart updated"},
    "coupon_applied": {"ar": "تم تطبيق الكوبون", "en": "Coupon applied"},
    "coupon_invalid": {"ar": "كود الكوبون غير صالح", "en": "Invalid coupon code"},
    "alert_exists": {
        "ar": "أنت مشترك بالفعل في التنبيه لهذا المنتج",
        "en": "You are already subscribed for this product",
    },
    "alert_created": {
        "ar": "تم التسجيل — سنخبرك عند توفر المنتج",
        "en": "Subscribed — we'll notify you when available",
    },
    "payment_saved": {"ar": "تم حفظ طريقة الدفع", "en": "Payment method saved"},
    "payment_deleted": {"ar": "تم حذف طريقة الدفع", "en": "Payment method deleted"},
    "newsletter_subscribed": {"ar": "تم الاشتراك في النشرة البريدية", "en": "Subscribed to newsletter"},
    "invalid_email": {"ar": "البريد الإلكتروني غير صالح", "en": "Invalid email"},
    "already_submitted": {
        "ar": "تم استلام طلبك مسبقاً — لن يتم إنشاء طلب مكرر.",
        "en": "Your order was already received — no duplicate was created.",
    },
    "seo": {"ar": "تحسين محركات البحث", "en": "SEO"},
    "meta_title_ar": {"ar": "عنوان الميتا (عربي)", "en": "Meta Title (AR)"},
    "meta_title_en": {"ar": "عنوان الميتا (إنجليزي)", "en": "Meta Title (EN)"},
    "meta_description_ar": {"ar": "وصف الميتا (عربي)", "en": "Meta Description (AR)"},
    "meta_description_en": {"ar": "وصف الميتا (إنجليزي)", "en": "Meta Description (EN)"},
    "meta_keywords": {"ar": "الكلمات المفتاحية", "en": "Meta Keywords"},
    "sitemap": {"ar": "خريطة الموقع", "en": "Sitemap"},
    "subdomain": {"ar": "النطاق الفرعي", "en": "Subdomain"},
    "custom_domain": {"ar": "النطاق المخصص", "en": "Custom Domain"},
    "in_english": {"ar": "بالإنجليزية", "en": "In English"},
    "crm": {"ar": "إدارة العملاء", "en": "CRM"},
    "id": {"ar": "المعرف", "en": "ID"},
    "quantity_for": {"ar": "الكمية لـ", "en": "Quantity for"},
    "excellent": {"ar": "ممتاز", "en": "Excellent"},
    "locked_by_platform": {"ar": "مقفل من المنصة", "en": "Locked by platform"},
    "units_in_warehouse": {"ar": "وحدة في المستودع", "en": "units in warehouse"},
    "min_for_order": {"ar": "الحد الأدنى للطلب", "en": "Minimum for order"},
    "usage_limit": {"ar": "حد الاستخدام", "en": "Usage limit"},
    "code_label": {"ar": "الرمز", "en": "Code"},
    "catalog_linked_online": {"ar": "مرتبط بالمتجر الإلكتروني فقط", "en": "Linked online only"},
}


def shop_lang(default="ar"):
    lang = (session.get("shop_lang") or session.get("language") or default or "ar").lower()
    return "en" if lang.startswith("en") else "ar"


def t(key, lang=None):
    """Resolve a storefront string.

    The storefront has its own compact catalogue (``STRINGS``) for the words
    that only the shop speaks. Everything else a storefront page needs — the
    WhatsApp checkout labels, the store reports, the product details — lives
    in the application catalogue (``utils.i18n.TRANSLATIONS``). Falling back to
    it means a storefront page can use the whole bilingual catalogue instead
    of rendering an unwrapped key to an Arabic customer.
    """
    lang = lang or shop_lang()
    entry = STRINGS.get(key, {})
    if entry:
        return entry.get(lang) or entry.get("ar") or key
    from utils.i18n import TRANSLATIONS

    entry = TRANSLATIONS.get(key, {})
    if entry:
        return entry.get(lang) or entry.get("ar") or key
    return key
