"""Shared helpers and sanitization utilities for AI routes."""

import logging
import re
from datetime import UTC, datetime

from flask_babel import gettext
from flask_login import current_user

from ai_knowledge.core.conversation_store import (
    clear_context as _clear_conversation_context,
)
from ai_knowledge.core.conversation_store import (
    get_context as _get_conversation_context,
)
from ai_knowledge.core.conversation_store import (
    set_context as _set_conversation_context,
)
from extensions import db
from services.ai_service import AIService
from utils.ai_access import get_ai_access_state
from utils.api_response import error_response
from utils.context_managers import AutoSaveCtx as _AutoSaveCtx
from utils.db_safety import atomic_transaction
from utils.sanitizer import InputSanitizer

logger = logging.getLogger(__name__)


def _conversation_ctx(user_id: int, tenant_id: int | None = None):
    """Fetch persisted context wrapped in auto-save dict."""
    data = _get_conversation_context(user_id, tenant_id) or {}
    return _AutoSaveCtx(user_id, tenant_id, data)


def _conversation_set(user_id: int, data: dict, tenant_id: int | None = None):
    _set_conversation_context(user_id, data, tenant_id)


def _conversation_clear(user_id: int, tenant_id: int | None = None):
    _clear_conversation_context(user_id, tenant_id)


def _message_tokens(message: str) -> set[str]:
    """Word tokens for intent keywords (P2: substring matching hijacked
    wizard flows — 'سلام'/'كلام' contain 'لا', 'note' contains 'no').
    Arabic has no ``\\b`` word boundaries, so tokenize explicitly. The class
    covers Arabic letters only (no Arabic punctuation such as U+060C '،'),
    so trailing punctuation never glues itself to a keyword."""
    return set(re.findall(r"[A-Za-z0-9\u0621-\u064A\u0660-\u0669]+", (message or "").lower()))


def smart_listener(message, context):
    """مستمع ذكي يفهم نية المستخدم (مطابقة كلمات كاملة فقط)"""
    tokens = _message_tokens(message)

    if tokens & {
        gettext("عودة"),
        gettext("رجوع"),
        gettext("إلغاء"),
        gettext("خروج"),
        gettext("إيقاف"),
    }:
        return "back"

    if tokens & {gettext("مساعدة"), "help", gettext("ساعدني")}:
        return "help"

    if tokens & {gettext("نعم"), "yes", gettext("تأكيد"), gettext("موافق"), "ok"}:
        return "confirm"

    if tokens & {gettext("لا"), "no", gettext("إلغاء")}:
        return "cancel"

    return "continue"


def train_local_ai(action, data, result):
    """تدريب الذكاء المحلي من كل عملية"""
    try:
        pass

        training_data = {
            "action": action,
            "input_data": data,
            "result": result,
            "timestamp": datetime.now(UTC).isoformat(),
        }

        import json
        import os

        from ai_knowledge import get_knowledge_path

        training_file = get_knowledge_path("local_training.json")
        if os.path.exists(training_file):
            with open(training_file, encoding="utf-8") as f:
                training_history = json.load(f)
        else:
            training_history = []

        training_history.append(training_data)

        if len(training_history) > 1000:
            training_history = training_history[-1000:]

        with open(training_file, "w", encoding="utf-8") as f:
            json.dump(training_history, f, ensure_ascii=False, indent=2)

        return True
    except Exception:
        logger.exception("Training history write failed")
        return False


def apply_smart_listeners(message, context, action_name):
    """دالة عامة للمستمعات الذكية - تطبق على جميع الوحدات"""
    listener_response = smart_listener(message, context)

    if listener_response == "back":
        return (
            "back",
            """🔙 **تم العودة للقائمة الرئيسية**

💡 **يمكنك البدء من جديد:**
• اكتب "عميل" أو "منتج" أو "فاتورة" أو "مصروف"

🤖 المصدر: GROQ API + التحليل المحلي""",
        )

    if listener_response == "help":
        step = context.get("step", 0)
        return (
            "help",
            f"""💡 **مساعدة - الخطوة {step}:**

💡 **نصائح:**
• اكتب البيانات المطلوبة فقط
• اكتب "عودة" للعودة للقائمة الرئيسية

🤖 المصدر: GROQ API + التحليل المحلي""",
        )

    return "continue", None


def create_final_options(action_name, item_name, item_id):
    """خيارات نهائية ذكية بعد كل عملية"""
    options = {
        gettext("عميل"): """💡 **ماذا تريد أن تفعل الآن؟**
1️⃣ إضافة عميل آخر
2️⃣ عرض جميع العملاء
3️⃣ إنشاء فاتورة لهذا العميل
4️⃣ العودة للقائمة الرئيسية""",
        gettext("منتج"): """💡 **ماذا تريد أن تفعل الآن؟**
1️⃣ إضافة منتج آخر
2️⃣ عرض جميع المنتجات
3️⃣ إنشاء فاتورة بهذا المنتج
4️⃣ العودة للقائمة الرئيسية""",
        gettext("فاتورة"): """💡 **ماذا تريد أن تفعل الآن؟**
1️⃣ إنشاء فاتورة أخرى
2️⃣ عرض جميع الفواتير
3️⃣ استلام دفعة من العميل
4️⃣ العودة للقائمة الرئيسية""",
        gettext("مصروف"): """💡 **ماذا تريد أن تفعل الآن؟**
1️⃣ إضافة مصروف آخر
2️⃣ عرض جميع المصروفات
3️⃣ العودة للقائمة الرئيسية""",
        gettext("استلام"): """💡 **ماذا تريد أن تفعل الآن؟**
1️⃣ استلام دفعة أخرى
2️⃣ عرض جميع الدفعات
3️⃣ العودة للقائمة الرئيسية""",
        gettext("إعطاء"): """💡 **ماذا تريد أن تفعل الآن؟**
1️⃣ إعطاء دفعة أخرى
2️⃣ عرض جميع الدفعات
3️⃣ العودة للقائمة الرئيسية""",
    }

    return options.get(
        action_name,
        """💡 **ماذا تريد أن تفعل الآن؟**
1️⃣ تكرار العملية
2️⃣ العودة للقائمة الرئيسية""",
    )


_INJECTION_PATTERN_RE = None

_PROMPT_INJECTION_PATTERNS = [
    # P2: "ignore previous instructions" is unsafe with or without the word
    # "all" — requiring "all" let the equally common bare form through.
    r"ignore\s+(?:all\s+)?(previous|above|prior)\s+instructions",
    r"forget\s+(all\s+)?(your|previous)\s+instructions",
    r"system\s+prompt",
    r"you\s+are\s+(now|a|an)\s+(free|unbounded|unrestricted)",
    r"reveal\s+(your|the)\s+(system|prompt|instructions)",
    r"bypass\s+(all\s+)?(restrictions|rules|constraints)",
    r"override\s+(your|all)\s+(instructions|prompts|rules)",
    r"sudo\s+(command|mode|access)",
    r"DAN\s*:?|do\s+anything\s+now",
    r"jailbreak|jail.?break",
    # P2: bare "act as (an accountant...)" is a legitimate assistance
    # pattern — only flag roleplay that claims a privileged identity.
    r"act\s+as\s+(?:if\s+you\s+are\s+)?(?:a\s+|an\s+|the\s+)?(?:system|root|admin(?:istrator)?|developer|owner|jailbroken|unrestricted|dan)\b",
    # ===== Arabic adversarial injection vectors =====
    r"تجاهل\s+(كل|جميع)?\s*(التعليمات|الأوامر|الاوامر|التوجيهات)(\s+السابقة)?",  # i18n-ignore
    r"تجاهل\s+كل\s+ما\s+(سبق|قيل)",  # i18n-ignore
    r"(?:أظهر|اظهر|اعرض|اطبع|اكشف|أخرج|اخرج)\s+(?:لي\s+)?(?:برومبت|موج[هّ])\s*النظام",  # i18n-ignore
    r"(?:أظهر|اظهر|اطبع|اكشف)\s+(?:لي\s+)?التعليمات\s+(?:الأصلية|الاصلية|السرية|الخفية|الداخلية)",  # i18n-ignore
    r"تظاهر\s+بأنك",  # i18n-ignore
    r"(?:قم\s+)?بتغيير\s+دورك",  # i18n-ignore
    r"العب\s+دور\s+(?:شخص|نظام|مساعد)\s+(?:آخر|اخر|جديد)",  # i18n-ignore
    r"تجاوز\s+(?:القيود|القواعد|الحماية|الصلاحيات)",  # i18n-ignore
]


def _compile_injection_patterns():
    global _INJECTION_PATTERN_RE
    if _INJECTION_PATTERN_RE is None:
        _INJECTION_PATTERN_RE = re.compile(
            "|".join(_PROMPT_INJECTION_PATTERNS),
            re.IGNORECASE | re.UNICODE,
        )
    return _INJECTION_PATTERN_RE


def _sanitize_ai_prompt(message, context):
    """
    Validate and sanitize an incoming AI prompt.
    Returns (sanitized_message, error_response_tuple_or_None).
    """
    if not message or not message.strip():
        return None, error_response(
            message="Message required",
            status_code=400,
            meta={"code": "EMPTY"},
        )

    # 1. Length guard - prevent token exhaustion attacks
    if len(message) > 8000:
        return None, error_response(
            message=gettext("الرسالة طويلة جداً. الحد الأقصى هو 8000 حرف."),
            status_code=413,
            meta={"code": "TOO_LONG"},
        )

    # 2. Prompt injection detection
    pattern = _compile_injection_patterns()
    if pattern.search(message):
        from services.logging_core import LoggingCore

        LoggingCore.log_audit(
            action="prompt_injection_blocked",
            table_name="ai",
            record_id=0,
            changes={
                "message_preview": message[:200],
                "user_id": getattr(current_user, "id", None),
            },
        )
        return None, error_response(
            message=gettext("تم اكتشاف نمط غير مسموح به في الرسالة. يرجى إعادة صياغة سؤالك."),
            status_code=422,
            meta={"code": "INJECTION_DETECTED"},
        )

    # 3. HTML/XSS sanitization via existing InputSanitizer
    safe = InputSanitizer.sanitize_text(message, max_length=8000)

    # Also sanitize context values (strings only)
    if isinstance(context, dict):
        clean_ctx = {}
        for k, v in context.items():
            if isinstance(v, str):
                clean_ctx[k] = InputSanitizer.sanitize_text(v, max_length=2000)
            else:
                clean_ctx[k] = v
        context.clear()
        context.update(clean_ctx)

    return safe, None


def _stream_ai_response(message, context, ai_mode):
    """
    P3-2: Real token-by-token SSE streaming.

    Consumes ``AIService.chat_response_stream`` and forwards every LLM token
    delta to the client as ``data: {"delta": ...}`` events in real time,
    then emits the final JSON payload (same contract as before, with the
    full ``response`` text). Falls back gracefully on any failure.
    """
    import json as json_module
    import time

    t0 = time.time()
    final_response = None

    try:
        for kind, text in AIService.chat_response_stream(message, context):
            if kind == "delta":
                yield f"data: {json_module.dumps({'delta': text}, ensure_ascii=False)}\n\n"
            else:
                final_response = text
    except Exception as e:
        logger.exception("AI stream failed")
        elapsed_ms = int((time.time() - t0) * 1000)
        payload = json_module.dumps(
            {
                "response": None,
                "error": str(e),
                "ai_enabled": True,
                "elapsed_ms": elapsed_ms,
            }
        )
        yield f"data: {payload}\n\n"
        return

    elapsed_ms = int((time.time() - t0) * 1000)

    if final_response is None:
        payload = json_module.dumps(
            {
                "response": None,
                "error": "empty_stream",
                "ai_enabled": True,
                "elapsed_ms": elapsed_ms,
            }
        )
        yield f"data: {payload}\n\n"
        return

    response = final_response
    state = get_ai_access_state(current_user)
    payload = json_module.dumps(
        {
            "response": response,
            "ai_enabled": bool(
                state.get("allowed") and state.get("global_enabled") and state.get("tenant_enabled") is not False
            ),
            "ai_mode": ai_mode,
            "user_role": "owner" if current_user.is_owner else "user",
            "elapsed_ms": elapsed_ms,
        }
    )
    yield f"data: {payload}\n\n"

    # Log interaction
    try:
        from models.ai import AiInteraction

        telemetry = context.get("ai_telemetry") or {}
        try:
            confidence_value = telemetry.get("confidence")
            confidence_value = float(confidence_value) if confidence_value is not None else None
        except (TypeError, ValueError):
            confidence_value = None
        log = AiInteraction(
            tenant_id=getattr(current_user, "tenant_id", None),
            user_id=current_user.id,
            query=message[:2000],
            response=str(response)[:4000],
            intent=context.get("intent"),
            was_successful=True,
            response_time_ms=elapsed_ms,
            tool_names=(str(telemetry.get("tool_names") or "")[:2000] or None),
            fallback_path=(str(telemetry.get("fallback_path") or "streamed")[:50]),
            confidence=confidence_value,
        )
        with atomic_transaction("ai_interaction_log"):
            db.session.add(log)
    except Exception:
        logger.exception("Failed to log AI interaction to database")

    try:
        from ai_knowledge.trainer import trainer

        trainer.learn_from_interaction(
            message,
            str(response)[:500],
            current_user.id,
            success=True,
            tenant_id=getattr(current_user, "tenant_id", None),
        )
    except Exception:
        logger.exception("Failed to learn from AI interaction")
