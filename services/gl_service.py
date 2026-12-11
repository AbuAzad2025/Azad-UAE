import logging
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from flask_babel import gettext

from extensions import db
from models import GLAccount, GLJournalEntry, GLJournalLine, GLPeriod
from models._constants import (
    GL_CONCEPT_REGISTRY,
    RESOLUTION_MODE_LIQUIDITY,
    RESOLUTION_MODE_MAPPING,
    RESOLUTION_MODE_NON_POSTING,
    RESOLUTION_MODE_RECORD,
)
from models.tenant import Tenant
from services import gl_helpers
from services.gl_account_resolver import (
    GLMappingError,
    is_dynamic_gl_mapping_enabled,
    resolve_gl_account,
)
from services.gl_tree_builder import GLTreeBuilder
from utils.currency_utils import resolve_tenant_base_currency
from utils.gl_tenant import assert_caller_tenant
from utils.logger import log_financial

logger = logging.getLogger(__name__)

_JE_SEQ: dict[str, int] = {}

# GL Account Concept Registry is now the single source of truth.
# All legacy GL_ACCOUNTS and GL_ACCOUNT_CONCEPTS have been removed.
# Use the unified resolution pipeline via GLService methods.


class GLService:
    @staticmethod
    def posting_line(
        account_key,
        *,
        debit=0,
        credit=0,
        description="",
        concept_code=None,
        account=None,
    ):
        # Modern unified path: always use concept_code for resolution
        # The modern resolution pipeline handles account resolution via GLService methods
        line = {
            "account": account,
            "debit": debit,
            "credit": credit,
            "description": description,
        }
        if concept_code:
            line["concept_code"] = concept_code
        return line

    @staticmethod
    def get_payment_debit_concept(method):
        m = (method or "").strip().lower()
        if m == "cash":
            return "CASH"
        if m in ("bank_transfer", "card", "bank"):
            return "BANK"
        if m == "cheque":
            return "CHEQUES_UNDER_COLLECTION"
        return "CASH"

    @staticmethod
    def get_payment_credit_concept(payment_method):
        m = (payment_method or "").strip().lower()
        if m == "cash":
            return "CASH"
        if m in ("bank_transfer", "card", "bank"):
            return "BANK"
        if m == "cheque":
            return "DEFERRED_CHEQUES_PAYABLE"
        return None

    @staticmethod
    def get_customer_credit_concept(customer):
        if customer and getattr(customer, "customer_type", None) == "partner":
            return "PARTNER_CURRENT_ACCOUNT"
        if customer and getattr(customer, "customer_type", None) == "merchant":
            return "MERCHANT_CURRENT_ACCOUNT"
        return "AR"

    @staticmethod
    def _resolve_journal_line_account(line, tenant_id, branch_id=None, ensure_core=True, missing_ok=False):
        account_code = line.get("account_code") or line.get("account")
        raw_concept = line.get("concept_code")
        concept_code = str(raw_concept or "").strip().upper()

        # ---- Determine resolution mode ----
        resolution_mode = None
        if concept_code:
            meta = GL_CONCEPT_REGISTRY.get(concept_code, {})
            resolution_mode = meta.get("resolution_mode", RESOLUTION_MODE_MAPPING)

            # A non-empty unknown concept must raise GLMappingError immediately
            if raw_concept and concept_code not in GL_CONCEPT_REGISTRY:
                raise GLMappingError(
                    tenant_id=tenant_id,
                    concept_code=raw_concept,
                    branch_id=branch_id,
                    issue=f"Unknown GL concept code: {raw_concept}",
                )

        # ---- Helper: validate an explicit account (tenant-owned, active, postable) ----
        def _validate_explicit(acct_code, branch_id=None):
            acct = gl_helpers.get_account(acct_code, tenant_id)
            if acct is None:
                raise GLMappingError(
                    tenant_id=tenant_id,
                    concept_code=concept_code or "EXPLICIT_ACCOUNT",
                    branch_id=branch_id,
                    issue=f"Explicit GL account {acct_code} does not exist for this tenant.",
                )
            if not acct.is_active:
                raise GLMappingError(
                    tenant_id=tenant_id,
                    concept_code=concept_code or "EXPLICIT_ACCOUNT",
                    branch_id=branch_id,
                    issue=f"Explicit GL account {acct_code} is inactive.",
                )
            if acct.is_header:
                raise GLMappingError(
                    tenant_id=tenant_id,
                    concept_code=concept_code or "EXPLICIT_ACCOUNT",
                    branch_id=branch_id,
                    issue=f"Explicit GL account {acct_code} is a header/group account.",
                )

            # Validate branch_id belongs to tenant_id when branch_id is supplied
            if branch_id is not None:
                from models import Branch

                branch = db.session.get(Branch, branch_id)
                if branch is None:
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code=concept_code or "EXPLICIT_ACCOUNT",
                        branch_id=branch_id,
                        issue=f"Branch {branch_id} does not exist.",
                    )
                if branch.tenant_id != tenant_id:
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code=concept_code or "EXPLICIT_ACCOUNT",
                        branch_id=branch_id,
                        issue=f"Branch {branch_id} belongs to a different tenant.",
                    )

                # For record mode: account.branch_id is None or equals branch_id
                # For liquidity mode: account.branch_id must equal branch_id exactly
                if resolution_mode == RESOLUTION_MODE_RECORD:
                    if acct.branch_id is not None and acct.branch_id != branch_id:
                        raise GLMappingError(
                            tenant_id=tenant_id,
                            concept_code=concept_code or "EXPLICIT_ACCOUNT",
                            branch_id=branch_id,
                            issue=f"Account {acct.code} branch_id {acct.branch_id} does not match required branch_id {branch_id} for record mode.",
                        )
                elif resolution_mode == RESOLUTION_MODE_LIQUIDITY:  # pragma: no cover
                    if acct.branch_id != branch_id:
                        raise GLMappingError(
                            tenant_id=tenant_id,
                            concept_code=concept_code or "EXPLICIT_ACCOUNT",
                            branch_id=branch_id,
                            issue=f"Account {acct.code} branch_id {acct.branch_id} does not match required branch_id {branch_id} for liquidity mode.",
                        )
            else:
                # Without branch_id: account.branch_id must be None exactly
                if acct.branch_id is not None:
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code=concept_code or "EXPLICIT_ACCOUNT",
                        branch_id=branch_id,
                        issue=f"Account {acct.code} has branch_id {acct.branch_id} but branch_id is required to be None.",
                    )

            return acct

        # ---- Mode-specific resolution ----
        # Non-posting is absolute - must fail regardless of dynamic mapping setting
        if resolution_mode == RESOLUTION_MODE_NON_POSTING:
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=branch_id,
                issue="Non-posting concept cannot be resolved in a journal entry.",
            )

        if is_dynamic_gl_mapping_enabled():
            if resolution_mode == RESOLUTION_MODE_LIQUIDITY:
                if not account_code:
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code=concept_code,
                        branch_id=branch_id,
                        issue="Liquidity-owned concept requires an explicit GL account code.",
                    )
                acct = _validate_explicit(account_code, branch_id)
                expected_kind = "cash" if concept_code == "CASH" else "bank"
                if getattr(acct, "liquidity_kind", None) != expected_kind:
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code=concept_code,
                        branch_id=branch_id,
                        issue=f"Account {account_code} liquidity_kind is '{getattr(acct, 'liquidity_kind', None)}', expected '{expected_kind}'.",
                    )
                return acct

            if resolution_mode == RESOLUTION_MODE_RECORD:
                if not line.get("explicit_account_allowed"):
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code=concept_code,
                        branch_id=branch_id,
                        issue="Record-owned concept requires explicit_account_allowed=True.",
                    )
                if not account_code:
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code=concept_code,
                        branch_id=branch_id,
                        issue="Record-owned concept requires an explicit GL account code.",
                    )
                return _validate_explicit(account_code, branch_id)

            # Mapping-owned (default) — resolve only through GLAccountMapping
            if concept_code:
                if ensure_core:
                    GLService.ensure_gl_mappings(tenant_id=tenant_id)
                account = resolve_gl_account(
                    tenant_id=tenant_id,
                    concept_code=concept_code,
                    branch_id=branch_id,
                )
                if account is not None:
                    return account

            if account_code:
                if concept_code:
                    # A concept was named and the tenant's mapping does not
                    # resolve it. That is the rail of the feature: the mapping
                    # governs, so a posting that names a concept nobody
                    # mapped is refused rather than posted somewhere else.
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code=concept_code,
                        branch_id=branch_id,
                        issue=(
                            f"No approved GL concept was provided for legacy hardcoded account code {account_code}."
                        ),
                    )
                # No concept at all: this is a legacy posting that names only an
                # account code. It falls through to the legacy resolution
                # below, exactly as it did before the dynamic mapping existed.
                # Refusing it would break every call site that has not been
                # converted to the concept vocabulary - and the alternative,
                # silently posting somewhere the caller did not ask for, is
                # worse than the legacy behaviour. A caller that names a
                # concept gets the tenant's mapping; a caller that names only
                # an account gets that account.

        # ---- Dynamic mapping explicitly disabled: refuse, never bypass ----
        if concept_code:
            account = resolve_gl_account(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=branch_id,
            )
            if account is not None:
                return account
            # A concept was named but mapping is off: falling through to the
            # hardcoded account would post the money to an account the tenant
            # never approved. Refuse loudly so the misconfiguration is visible.
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=branch_id,
                issue=(
                    "ENABLE_DYNAMIC_GL_MAPPING is disabled; refusing to resolve GL concept "
                    "through the legacy hardcoded-account fallback."
                ),
            )

        # ---- Legacy fallback: only for lines that name an account code, no concept ----
        if not account_code:
            # Reachable in both modes: a line that names neither an account
            # nor a concept that resolves to one. The old text ("...when
            # dynamic mapping is disabled") described only the legacy mode,
            # but the flag can be on and the line still arrive here empty.
            raise ValueError(
                "GL account code is required: no account was named and no GL concept resolved to an account."
            )

        account = gl_helpers.get_account(account_code, tenant_id)
        if account is None and ensure_core:
            GLService.ensure_core_accounts(tenant_id=tenant_id)
            account = gl_helpers.get_account(account_code, tenant_id)
        if account is None:
            if missing_ok:
                return None
            raise ValueError(f"GL account {account_code} not found")
        if getattr(account, "is_header", False) and not line.get("explicit_account_allowed"):
            raise ValueError(f"Cannot post to header GL account {account_code}")
        if not getattr(account, "is_active", True):
            raise ValueError(f"GL account {account_code} is inactive")
        return account

    @staticmethod
    def _resolve_report_account(concept_code, tenant_id=None, branch_id=None, legacy_code=None):
        """Resolve the GL account a READ-ONLY report should read.

        A report is a read. It must answer even when the tenant has no chart
        of accounts yet, and it must never create one as a side effect. So
        this resolver never provisions (``ensure_core=False``) and never
        raises: a concept the tenant has not mapped resolves to ``None``, and
        the report treats that account's balance as zero.

        The posting rail is untouched. ``_resolve_journal_line_account`` still
        refuses a posting that names a concept nobody mapped - that rail is
        the point of the dynamic mapping, and a report must not weaken it.
        """
        concept = str(concept_code or "").strip().upper()
        if not concept:
            return None
        line: dict[str, Any] = {"concept_code": concept}
        if legacy_code:
            line["account"] = legacy_code
        try:
            return GLService._resolve_journal_line_account(
                line,
                tenant_id,
                branch_id=branch_id,
                ensure_core=False,
                missing_ok=True,
            )
        except (GLMappingError, ValueError):
            logger.debug(
                "Report probe could not resolve concept %s for tenant %s; reporting it as zero",
                concept,
                tenant_id,
                exc_info=True,
            )
            return None

    @staticmethod
    def create_journal_entry(
        date,
        description,
        lines,
        user_id=None,
        branch_id=None,
        reference_type=None,
        reference_id=None,
        tenant_id=None,
        currency=None,
        exchange_rate=None,
        entry_type="auto",
        allow_closed_period=False,
        notes=None,
    ):
        """Standardized GL Entry Creation"""

        tenant_id = tenant_id or gl_helpers.resolve_posting_tenant_id(branch_id=branch_id, user_id=user_id)
        # A caller-supplied tenant must match the tenant of the authenticated
        # request; a mismatch is a cross-tenant posting attempt, not a fallback.
        assert_caller_tenant(tenant_id)

        # An entry with no lines is not a balanced entry - it is not an entry.
        # post_or_fail has always refused this, but create_manual_entry reaches the
        # ledger through post_entry and so skipped that guard, which let an empty
        # manual-entry form write a real row with nothing in it. Every posting path
        # funnels through here, so the check belongs here rather than at each caller.
        if not lines:
            raise ValueError(gettext(f'لا يمكن ترحيل "{description}" بدون سطور قيد.'))

        gl_helpers.assert_period_open(date, tenant_id, allow_closed_period=allow_closed_period)
        entry_number = gl_helpers.next_entry_number(tenant_id, date)

        from models import Branch
        from utils.field_validators import (
            validate_gl_line_sides,
            validate_reference_type_write,
        )

        # Validate tenant/branch isolation at journal-entry boundary
        if branch_id is not None:
            branch = db.session.get(Branch, branch_id)
            if branch is None:
                raise GLMappingError(
                    tenant_id=tenant_id,
                    concept_code="JOURNAL_ENTRY_BRANCH",
                    branch_id=branch_id,
                    issue=f"Branch {branch_id} does not exist.",
                )
            if branch.tenant_id != tenant_id:
                raise GLMappingError(
                    tenant_id=tenant_id,
                    concept_code="JOURNAL_ENTRY_BRANCH",
                    branch_id=branch_id,
                    issue=(f"Branch {branch_id} belongs to tenant {branch.tenant_id}, not tenant {tenant_id}."),
                )

        # Resolve currency from tenant if not provided
        if currency is None:
            try:
                tenant = db.session.get(Tenant, tenant_id)
                currency = resolve_tenant_base_currency(tenant)
            except Exception:
                logger.debug("Tenant-scoped currency resolution failed; retrying by tenant id", exc_info=True)
                currency = resolve_tenant_base_currency(tenant_id=tenant_id)
        # A missing rate may be parity only for a base-currency entry; for a
        # foreign-currency entry a missing/invalid/non-positive/non-finite
        # rate is a financial error, not silently 1.
        base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
        same_currency = (currency or "").upper() == (base_currency or "").upper()
        if exchange_rate is None:
            if not same_currency:
                raise ValueError(f'Exchange rate required for foreign-currency entry "{description}".')
            exchange_rate = Decimal("1")
        else:
            try:
                exchange_rate = Decimal(str(exchange_rate))
            except (ValueError, TypeError, ArithmeticError) as exc:
                raise ValueError(f"Invalid exchange rate: {exchange_rate!r}") from exc
            if not exchange_rate.is_finite() or exchange_rate <= Decimal("0"):
                raise ValueError(f"Invalid exchange rate: {exchange_rate!r}")
        # For a base-currency entry no conversion should happen at all.
        if same_currency:
            exchange_rate = Decimal("1")

        # Validate line branch_id belongs to same tenant if provided (for lines with explicit branch_id)
        for line in lines:
            line_branch_id = line.get("branch_id")
            if line_branch_id is not None:
                line_branch = db.session.get(Branch, line_branch_id)
                if line_branch is None:
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code="JOURNAL_LINE_BRANCH",
                        branch_id=line_branch_id,
                        issue=f"Line branch {line_branch_id} does not exist.",
                    )
                if line_branch.tenant_id != tenant_id:
                    raise GLMappingError(
                        tenant_id=tenant_id,
                        concept_code="JOURNAL_LINE_BRANCH",
                        branch_id=line_branch_id,
                        issue=(
                            f"Line branch {line_branch_id} belongs to tenant "
                            f"{line_branch.tenant_id}, not tenant {tenant_id}."
                        ),
                    )

        entry = GLJournalEntry(
            tenant_id=tenant_id,
            entry_number=entry_number,
            entry_date=date,
            description=description,
            created_by=user_id,
            branch_id=branch_id,
            entry_type=entry_type,
            is_posted=False,  # New entries start as draft, require validation
            status="draft",  # Default to draft - must be validated before posting
            currency=currency,
            exchange_rate=exchange_rate,
            reference_type=validate_reference_type_write(reference_type),
            reference_id=reference_id,
            notes=notes,
        )
        db.session.add(entry)
        db.session.flush()

        total_debit = Decimal("0")
        total_credit = Decimal("0")

        for line in lines:
            account = GLService._resolve_journal_line_account(line, tenant_id, branch_id=branch_id)
            if getattr(account, "is_header", False) and not line.get("explicit_account_allowed"):
                raise ValueError(  # pragma: no cover - unreachable: _resolve rejects headers without the flag
                    gettext(f"لا يمكن القيد على الحساب الرئيسي: {getattr(account, 'full_name', account.code)}")
                )
            debit = Decimal(str(line.get("debit", 0)))
            credit = Decimal(str(line.get("credit", 0)))
            validate_gl_line_sides(debit, credit)

            original_debit = Decimal(str(line.get("original_debit", line.get("debit", 0))))
            original_credit = Decimal(str(line.get("original_credit", line.get("credit", 0))))
            gl_line = GLJournalLine(
                tenant_id=tenant_id,
                entry_id=entry.id,
                account_id=account.id,
                debit=debit,
                credit=credit,
                description=line.get("description", description),
                amount=original_debit - original_credit,
                amount_aed=debit - credit,
                explicit_account_allowed=line.get("explicit_account_allowed", False),
                # الأبعاد المالية
                branch_id=line.get("branch_id") or branch_id,
                warehouse_id=line.get("warehouse_id"),
                cost_center_id=line.get("cost_center_id"),
                profit_center_id=line.get("profit_center_id"),
                partner_id=line.get("partner_id"),
            )
            db.session.add(gl_line)
            total_debit += debit
            total_credit += credit

        entry.total_debit = total_debit
        entry.total_credit = total_credit

        if abs(total_debit - total_credit) > gl_helpers.balance_tolerance(currency):
            from services.gl_posting import UnbalancedJournalEntryError

            log_financial(
                f"Unbalanced journal entry blocked: debit={total_debit} credit={total_credit}",
                tenant_id=tenant_id,
                event="gl_unbalanced_entry",
                entry_number=entry_number,
                total_debit=str(total_debit),
                total_credit=str(total_credit),
                reference_type=reference_type,
                reference_id=reference_id,
            )
            raise UnbalancedJournalEntryError(gettext(f"القيد غير متوازن: مدين={total_debit} دائن={total_credit}"))

        # ``lines`` is a dynamic relationship: until the lines are flushed they
        # are invisible to any query that reads the entry back (validation
        # included). Flush after the balance gate - flushing an unbalanced
        # entry would trip the model's own flush-time balance guard before the
        # telemetry above is written - and only inside the caller's transaction.
        db.session.flush()
        return entry

    @staticmethod
    def ensure_core_accounts(tenant_id=None, cleanup_extra=False):
        """
        Create chart of accounts for the active or specified tenant.
        يستخدم GLTreeBuilder للبناء والتصحيح التلقائي.

        Args:
            tenant_id: معرف المستأجر (اختياري)
            cleanup_extra: إذا كان True، سيتم إيقاف الحسابات غير الأساسية

        Returns:
            dict: تقرير بالتغييرات التي تمت. يحتوي على مفتاح ``accounts``
                  وهو خريطة ``{code: GLAccount}`` للحسابات التي تم إنشاؤها/استرجاعها
                  (created/retrieved) والتي يمكن للمتصلين استهلاكها مباشرة دون
                  إضافة استعلامات إضافية.
        """
        if tenant_id is None:
            # Boot/seed caller: explicit opt-in to the sole-tenant auto-pick.
            tenant_id = gl_helpers.resolve_tenant_id(strict=False)

        # استخدام GLTreeBuilder للبناء أو تصحيح الشجرة
        audit_report = GLTreeBuilder.build(tenant_id, cleanup_extra=cleanup_extra)

        # تسجيل التقرير (للإحتياط)
        if (
            audit_report["created"]
            or audit_report["updated"]
            or audit_report["converted"]
            or audit_report["deactivated"]
        ):
            from flask import current_app

            current_app.logger.info(f"GLTreeBuilder: Tenant {tenant_id} report: {audit_report}")

        if is_dynamic_gl_mapping_enabled():
            mapping_report = GLService.ensure_gl_mappings(tenant_id=tenant_id)
            audit_report["gl_mappings"] = mapping_report

        return audit_report

    @staticmethod
    def ensure_gl_mappings(tenant_id=None):
        """Provision GLAccountMapping rows required when dynamic GL mapping is enabled."""
        from models import Tenant
        from services.gl_provisioning_service import (
            GLProvisioningService,
            ProvisionResult,
        )

        if not is_dynamic_gl_mapping_enabled():
            return {"created_mappings": 0, "skipped_mappings": 0}

        if tenant_id is None:
            # Boot/seed caller: explicit opt-in to the sole-tenant auto-pick.
            tenant_id = gl_helpers.resolve_tenant_id(strict=False)

        tenant = db.session.get(Tenant, tenant_id)
        if not tenant:
            return {
                "created_mappings": 0,
                "skipped_mappings": 0,
                "errors": ["tenant not found"],
            }

        result = ProvisionResult(tenant_id=tenant_id)
        GLProvisioningService._provision_module_mappings(tenant, result)
        if result.errors:
            from flask import current_app

            for err in result.errors:
                current_app.logger.warning("GL mapping provision: %s", err)
        db.session.flush()
        return {
            "created_mappings": result.created_mappings,
            "skipped_mappings": result.skipped_mappings,
            "errors": result.errors,
        }

    @staticmethod
    def validate_account_tree(tenant_id=None):
        """التحقق من سلامة شجرة الحسابات"""
        if tenant_id is None:
            # Provisioning/boot caller: explicit opt-in to the auto-pick.
            tenant_id = gl_helpers.resolve_tenant_id(strict=False)

        return GLTreeBuilder.validate_tree(tenant_id)

    @staticmethod
    def post_entry(
        lines,
        description,
        reference_type=None,
        reference_id=None,
        date=None,
        currency=None,
        exchange_rate=None,
        branch_id=None,
        user_id=None,
        tenant_id=None,
        entry_type="auto",
    ):
        """
        Wrapper for create_journal_entry: converts amounts to tenant base currency and creates balanced entry.
        """
        if tenant_id is not None:
            assert_caller_tenant(tenant_id)
        if not currency:
            currency = resolve_tenant_base_currency(tenant_id=tenant_id)
        # Keep an explicit value: a foreign-currency entry with rate 0 must be
        # refused below. Truthiness coercion used to turn 0 into 1 and let it
        # through at parity.
        base_currency = resolve_tenant_base_currency(tenant_id=tenant_id)
        same_currency = bool(currency) and currency.upper() == base_currency.upper()
        try:
            if exchange_rate is None:
                if not same_currency:
                    # A missing rate may default to parity only for a
                    # base-currency entry; foreign-currency entries require a
                    # positive, finite rate.
                    raise ValueError("missing exchange rate")
                rate = Decimal("1")
            else:
                rate = Decimal(str(exchange_rate))
                if not rate.is_finite() or rate <= 0:
                    raise ValueError("non-positive or non-finite rate")
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise ValueError(
                gettext(f'سعر صرف غير صالح للقيد "{lines[0].get("description", "") if lines else ""}": {exchange_rate}')
            ) from exc
        # For a base-currency entry no conversion should happen at all; a
        # caller-supplied non-1 rate must not distort amounts.
        if same_currency:
            rate = Decimal("1")
        adapted_lines = []
        for line in lines:
            # Missing leg means no amount; a present-but-invalid value is not
            # silently converted to zero.
            orig_debit = Decimal(str(line.get("debit", 0)))
            orig_credit = Decimal(str(line.get("credit", 0)))
            if not orig_debit.is_finite() or not orig_credit.is_finite():
                raise ValueError("non-finite journal line amount")
            debit = (orig_debit * rate).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            credit = (orig_credit * rate).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            adapted_lines.append(
                {
                    "account_code": line.get("account_code") or line.get("account"),
                    "concept_code": line.get("concept_code"),
                    "explicit_account_allowed": line.get("explicit_account_allowed", False),
                    "debit": debit,
                    "credit": credit,
                    "original_debit": orig_debit,
                    "original_credit": orig_credit,
                    "description": line.get("description", description),
                    "branch_id": line.get("branch_id") or branch_id,
                    "warehouse_id": line.get("warehouse_id"),
                    "cost_center_id": line.get("cost_center_id"),
                    "profit_center_id": line.get("profit_center_id"),
                    "partner_id": line.get("partner_id"),
                }
            )
        entry_date = date or datetime.now(UTC)
        entry = GLService.create_journal_entry(
            entry_date,
            description,
            adapted_lines,
            user_id=user_id,
            branch_id=branch_id,
            reference_type=reference_type,
            reference_id=reference_id,
            tenant_id=tenant_id,
            currency=currency,
            exchange_rate=rate,
            entry_type=entry_type,
        )
        return entry

    @staticmethod
    def get_vat_report(date_from=None, date_to=None, branch_id=None, tenant_id=None):
        """VAT summary: output (2121 credits) vs input (2122 debits). Includes posted entries only.

        This is a read, so it degrades instead of refusing to render: the two
        VAT accounts are resolved through the tenant's concept mapping, and an
        account the tenant has not mapped - or a tenant that has no chart of
        accounts at all - contributes a zero balance instead of an error. The
        report never provisions the chart while reading it.
        """
        from sqlalchemy import func

        from utils.tax_settings import is_tax_enabled

        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)
        if tenant_id is not None and not is_tax_enabled(tenant_id):
            return {
                "vat_output": 0.0,
                "vat_input": 0.0,
                "net_vat": 0.0,
                "tenant_id": tenant_id,
                "date_from": date_from,
                "date_to": date_to,
                "branch_id": branch_id,
                "tax_disabled": True,
                "unresolved_accounts": [],
            }
        output_acc = GLService._resolve_report_account(
            "VAT_OUTPUT",
            tenant_id=tenant_id,
            branch_id=branch_id,
        )
        input_acc = GLService._resolve_report_account(
            "VAT_INPUT",
            tenant_id=tenant_id,
            branch_id=branch_id,
        )
        unresolved = []
        if not output_acc:
            unresolved.append("VAT_OUTPUT")
        if not input_acc:
            unresolved.append("VAT_INPUT")
        result = {
            "vat_output": 0.0,
            "vat_input": 0.0,
            "net_vat": 0.0,
            "tenant_id": tenant_id,
            "date_from": date_from,
            "date_to": date_to,
            "branch_id": branch_id,
            "unresolved_accounts": unresolved,
        }
        if not output_acc and not input_acc:
            return result

        def _sum_side(account: Any, side: str):
            if not account:
                return Decimal("0")
            q = (
                db.session.query(func.coalesce(func.sum(getattr(GLJournalLine, side)), 0))
                .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
                .filter(
                    GLJournalLine.account_id == account.id,
                    GLJournalEntry.status == "posted",
                )
            )
            if tenant_id is not None:
                q = q.filter(GLJournalEntry.tenant_id == int(tenant_id))
            if branch_id:
                q = q.filter(GLJournalEntry.branch_id == branch_id)
            if date_from:
                q = q.filter(func.date(GLJournalEntry.entry_date) >= date_from)
            if date_to:
                q = q.filter(func.date(GLJournalEntry.entry_date) <= date_to)
            return Decimal(str(q.scalar() or 0))

        vat_output = _sum_side(output_acc, "credit") - _sum_side(output_acc, "debit")
        vat_input = _sum_side(input_acc, "debit") - _sum_side(input_acc, "credit")
        result["vat_output"] = float(vat_output)
        result["vat_input"] = float(vat_input)
        result["net_vat"] = float(vat_output - vat_input)
        result["settlements"] = GLService.vat_settlements_by_period(
            date_from=date_from,
            date_to=date_to,
            branch_id=branch_id,
            tenant_id=tenant_id,
        )
        return result

    @staticmethod
    def vat_settlements_by_period(date_from=None, date_to=None, branch_id=None, tenant_id=None):
        """VAT settlements already posted, keyed by the period they settle.

        A settlement is a journal entry tagged ``VAT_SETTLEMENT|YYYY-MM`` in
        its notes. Reporting it per period — rather than folding it into the
        lifetime VAT control balance — makes it possible to tell which months
        have actually been remitted to the tax authority. This is a read-only
        disclosure; it never creates or changes a posting.
        """
        import re

        from sqlalchemy import func

        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)
        query = GLJournalEntry.query.filter(
            GLJournalEntry.status == "posted",
            GLJournalEntry.notes.like("%VAT_SETTLEMENT|%"),
        )
        if tenant_id is not None:
            query = query.filter(GLJournalEntry.tenant_id == int(tenant_id))
        if branch_id:
            query = query.filter(GLJournalEntry.branch_id == branch_id)
        if date_from:
            query = query.filter(func.date(GLJournalEntry.entry_date) >= date_from)
        if date_to:
            query = query.filter(func.date(GLJournalEntry.entry_date) <= date_to)

        settlements = {}
        for entry in query.all():
            marker = re.search(r"VAT_SETTLEMENT\|(\d{4}-\d{2})\|", entry.notes or "")
            if not marker:
                continue
            amount = Decimal(str(entry.total_debit or 0)) - Decimal(str(entry.total_credit or 0))
            period = marker.group(1)
            settlements[period] = settlements.get(period, Decimal("0")) + amount
        return {period: float(amount) for period, amount in settlements.items()}

    @staticmethod
    def reverse_entry(reference_type=None, reference_id=None, description=None, tenant_id=None):
        """عكس جميع القيود المرتبطة بمرجع (مثل فاتورة بيع/شراء/سند)."""
        from utils.gl_reference_types import ref_variants

        if not reference_type or reference_id is None:
            return None
        variants = ref_variants(reference_type)
        query = GLJournalEntry.query.filter(
            GLJournalEntry.reference_type.in_(variants),
            GLJournalEntry.reference_id == reference_id,
            GLJournalEntry.is_reversed.is_(False),
        )
        if tenant_id is None:
            tenant_id = gl_helpers.resolve_posting_tenant_id()
        assert_caller_tenant(tenant_id)
        query = query.filter_by(tenant_id=int(tenant_id))
        entries = query.order_by(GLJournalEntry.id.desc()).all()
        for entry in entries:
            entry.reverse_entry(description=description)
        return entries

    @staticmethod
    def resolve_liquidity_branch(liquidity_kind, branch_id=None, tenant_id=None):
        """The branch a liquidity hit lands in when the poster has no branch context.

        ``get_default_liquidity_account`` already answers "which account": one
        active row is unambiguous. The posting validator additionally requires
        ``branch_id`` to match the account's own branch, so returning the code
        alone is not enough for a caller with ``branch_id=None``: the money
        would resolve to e.g. drawer ``1110-B47`` and then be refused because
        the post requests ``branch_id=None``.

        When no branch is named and the tenant has exactly one active
        liquidity account of this kind, its branch is returned (the money has
        exactly one drawer); the caller stamps it on the entry and the
        document so everything agrees. With more than one, there is nothing
        to choose and the caller stays branchless - the resolver refuses
        loudly, exactly as before.
        """
        kind = (liquidity_kind or "").strip().lower()
        if kind not in ("cash", "bank"):
            raise ValueError(f"Unsupported liquidity account kind: {liquidity_kind}")
        if branch_id:
            return int(branch_id)
        if not tenant_id:
            return None
        rows = GLAccount.query.filter_by(
            tenant_id=int(tenant_id),
            liquidity_kind=kind,
            is_active=True,
            is_header=False,
        ).all()
        # Exactly one candidate and it is branch-scoped: the money has exactly
        # one drawer, so the poster may use it. Anything else is ambiguous and
        # the caller stays branchless - the resolver then refuses loudly.
        if len(rows) == 1 and rows[0].branch_id:
            return int(rows[0].branch_id)
        return None

    @staticmethod
    def get_default_liquidity_account(liquidity_kind, branch_id=None, tenant_id=None):
        kind = (liquidity_kind or "").strip().lower()
        if kind not in ("cash", "bank"):
            raise ValueError(f"Unsupported liquidity account kind: {liquidity_kind}")

        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)
        GLService.ensure_core_accounts(tenant_id=tenant_id)

        query = GLAccount.query.filter_by(
            tenant_id=int(tenant_id),
            liquidity_kind=kind,
            is_active=True,
            is_header=False,
        )
        if branch_id:
            account = (
                query.filter_by(branch_id=int(branch_id))
                .order_by(GLAccount.is_default_liquidity.desc(), GLAccount.id.asc())
                .first()
            )
            if account:
                return account.code
            raise ValueError(f"No default {kind} account configured for branch_id={branch_id}")

        accounts = query.order_by(GLAccount.is_default_liquidity.desc(), GLAccount.id.asc()).all()
        if len(accounts) == 1:
            return accounts[0].code
        if not accounts:
            raise ValueError(f"No default {kind} account configured for tenant_id={tenant_id}")
        raise ValueError(
            f"Multiple {kind} accounts exist for tenant_id={tenant_id}; branch_id is required to avoid ambiguous posting"
        )

    @staticmethod
    def get_payment_debit_account(method, branch_id=None, tenant_id=None):
        m = (method or "").strip()
        if m == "cash":
            return GLService.get_default_liquidity_account("cash", branch_id=branch_id, tenant_id=tenant_id)
        if m in ("bank_transfer", "card"):
            return GLService.get_default_liquidity_account("bank", branch_id=branch_id, tenant_id=tenant_id)
        if m == "cheque":
            concept = "CHEQUES_UNDER_COLLECTION"
            if tenant_id is None:
                raise ValueError("A tenant is required to resolve the cheque-in-collection account.")
            if is_dynamic_gl_mapping_enabled():
                account = resolve_gl_account(
                    tenant_id=tenant_id,
                    concept_code=concept,
                    branch_id=branch_id,
                )
                if account:
                    return account.code
                raise GLMappingError(
                    tenant_id=tenant_id,
                    concept_code=concept,
                    branch_id=branch_id,
                    issue="No GL account mapping found for cheque debit account.",
                )
            # Legacy mode must still use the dedicated account, not cash:
            # the line is tagged CHEQUES_UNDER_COLLECTION and silently posting
            # it to a drawer made the two flag states disagree.
            legacy_code = str(GL_CONCEPT_REGISTRY[concept]["legacy_code"])
            GLService.ensure_core_accounts(tenant_id=tenant_id)
            account = gl_helpers.get_account(legacy_code, tenant_id)
            if account and account.is_active and not account.is_header:
                return account.code
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept,
                branch_id=branch_id,
                issue=f"Cheque-in-collection account {legacy_code} is missing, inactive or a header.",
            )
        return GLService.get_default_liquidity_account("cash", branch_id=branch_id, tenant_id=tenant_id)

    @staticmethod
    def _customer_credit_fallback_code(customer, branch_id=None, tenant_id=None):
        """الحساب الاحتياطي لرصيد العميل عبر خريطة المفاهيم."""
        customer_type = getattr(customer, "customer_type", None) if customer else None
        if customer_type == "partner":
            concept = "PARTNER_CURRENT_ACCOUNT"
        elif customer_type == "merchant":
            concept = "MERCHANT_CURRENT_ACCOUNT"
        else:
            concept = "AR"
        static = str(GL_CONCEPT_REGISTRY[concept]["legacy_code"])
        try:
            return GLService.get_account_code_for_concept(concept, branch_id=branch_id, tenant_id=tenant_id)
        except (GLMappingError, ValueError):
            # The mapping API refuses loudly when the concept has no mapping or
            # the feature is off; the static codes are the legacy fallback the
            # callers still rely on when there is nothing to map through.
            return static

    @staticmethod
    def get_customer_credit_account(customer, branch_id=None, tenant_id=None):
        """Return the GL account code that carries a customer's credit balance.

        The tenant's own mapping decides the account while dynamic mapping is
        on. When that mapping cannot be resolved the helper degrades to the
        documented static fallback - the account the legacy path used -
        exactly as its sibling ``get_account_code_for_concept`` does. A
        helper that raises where its sibling hands back a code is a trap for
        callers: it aborts the whole document before the posting boundary
        can apply its own rule, and the rule lives there - a line that
        names a concept nobody mapped is refused when it is posted, not
        when the code for it is picked.
        """
        concept = GLService.get_customer_credit_concept(customer)
        fallback_code = GLService._customer_credit_fallback_code(customer, branch_id=branch_id, tenant_id=tenant_id)
        if not (tenant_id and is_dynamic_gl_mapping_enabled()):
            return fallback_code
        try:
            account = resolve_gl_account(
                tenant_id=tenant_id,
                concept_code=concept,
                branch_id=branch_id,
            )
        except GLMappingError:
            logger.debug("No dynamic GL mapping for concept %s; trying static fallback", concept, exc_info=True)
            account = None
        return account.code if account else fallback_code

    @staticmethod
    def create_manual_entry(
        description,
        lines,
        entry_date=None,
        notes=None,
        created_by=None,
        currency=None,
        exchange_rate=1.0,
        branch_id=None,
        tenant_id=None,
    ):
        """إنشاء قيد يدوي — يستخدم post_entry بعد التحقق من الحسابات."""
        from flask_login import current_user

        entry_date = entry_date or datetime.now(UTC)

        if not branch_id:
            if created_by:
                from models import User

                user = db.session.get(User, created_by)
                if user:
                    branch_id = user.branch_id
            elif hasattr(current_user, "is_authenticated") and current_user.is_authenticated:
                branch_id = current_user.branch_id

        user_id = created_by or (
            current_user.id if hasattr(current_user, "is_authenticated") and current_user.is_authenticated else None
        )
        tenant_id = tenant_id or gl_helpers.resolve_posting_tenant_id(branch_id=branch_id, user_id=user_id)
        assert_caller_tenant(tenant_id)

        for line_data in lines:
            account_code = line_data.get("account_code") or line_data.get("account")
            account = gl_helpers.get_account(account_code, tenant_id)
            if not account:
                GLService.ensure_core_accounts(tenant_id=tenant_id)
                account = gl_helpers.get_account(account_code, tenant_id)
            if not account:
                raise ValueError(gettext(f"الحساب {account_code} غير موجود"))
            if account.is_header:
                raise ValueError(gettext(f"الحساب {account.full_name} هو حساب رئيسي ولا يمكن إضافة قيود عليه"))
            if not getattr(account, "is_active", True):
                raise ValueError(gettext(f"الحساب {account.full_name} غير نشط ولا يمكن إضافة قيود عليه"))

        entry = GLService.post_entry(
            lines,
            description=description,
            date=entry_date,
            currency=currency,
            exchange_rate=exchange_rate,
            branch_id=branch_id,
            user_id=user_id,
            tenant_id=tenant_id,
            entry_type="manual",
        )
        if notes:
            entry.notes = notes
            db.session.flush()
        return entry

    @staticmethod
    def get_account_balance_for_branch(account_id, branch_id=None, tenant_id=None):
        """رصيد حساب محدد مع عزل اختياري للفرع (عند اللزوم). branch_id=None = كل الفروع."""
        from sqlalchemy import func

        account = db.session.get(GLAccount, account_id)
        if not account:
            return None
        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)
        q = (
            db.session.query(func.sum(GLJournalLine.amount_aed))
            .filter(GLJournalLine.account_id == account_id)
            .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
            .filter(GLJournalEntry.status == "posted")
        )
        if tenant_id is not None:
            q = q.filter(GLJournalEntry.tenant_id == int(tenant_id))
        if branch_id:
            q = q.filter(GLJournalEntry.branch_id == branch_id)
        total = q.scalar() or Decimal("0")
        if account.type in ("liability", "equity", "revenue"):
            total = -total
        return float(total)

    @staticmethod
    def get_account_statement(account_id, date_from=None, date_to=None, branch_id=None, tenant_id=None):
        """كشف حساب تفصيلي. عند تمرير branch_id يُعزل العرض لقيود الفرع فقط."""
        from sqlalchemy import func

        account = db.session.get(GLAccount, account_id)
        if not account:
            return None
        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)

        query = (
            GLJournalLine.query.filter_by(account_id=account_id)
            .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
            .filter(GLJournalEntry.status == "posted")
        )

        if tenant_id is not None:
            query = query.filter(GLJournalEntry.tenant_id == int(tenant_id))
        if branch_id:
            query = query.filter(GLJournalEntry.branch_id == branch_id)

        if date_from:
            query = query.filter(func.date(GLJournalEntry.entry_date) >= date_from)

        if date_to:
            query = query.filter(func.date(GLJournalEntry.entry_date) <= date_to)

        # ترتيب حتمي: التاريخ ثم معرّف القيد لضمان ثبات الرصيد الجاري
        # بين قيود نفس اليوم.
        lines = query.order_by(GLJournalEntry.entry_date, GLJournalEntry.id).all()

        # حساب الرصيد الافتتاحي — القيود المرحّلة فقط، وما قبل الفترة فقط.
        # بدون date_from لا يوجد رصيد افتتاحي (كل الحركات ضمن الفترة)،
        # وإلا تُحسب الحركات مرتين (مضاعفة الرصيد الختامي).
        opening_balance = 0
        if date_from:
            opening_query = (
                GLJournalLine.query.filter_by(account_id=account_id)
                .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
                .filter(GLJournalEntry.status == "posted")
            )

            if tenant_id is not None:
                opening_query = opening_query.filter(GLJournalEntry.tenant_id == int(tenant_id))
            if branch_id:
                opening_query = opening_query.filter(GLJournalEntry.branch_id == branch_id)

            opening_query = opening_query.filter(func.date(GLJournalEntry.entry_date) < date_from)

            opening_lines = opening_query.all()
            opening_debit = sum(line.debit for line in opening_lines)
            opening_credit = sum(line.credit for line in opening_lines)

            # حساب الرصيد بناءً على نوع الحساب
            if account.type in ["asset", "expense"]:
                opening_balance = opening_debit - opening_credit
            else:  # liability, equity, revenue
                opening_balance = opening_credit - opening_debit

        # إنشاء كشف الحساب
        running_balance = opening_balance
        transactions = []

        for line in lines:
            debit_val = line.debit
            credit_val = line.credit

            if account.type in ["asset", "expense"]:
                running_balance += debit_val - credit_val
            else:
                running_balance += credit_val - debit_val

            transactions.append(
                {
                    "date": line.entry.entry_date,
                    "entry_id": line.entry_id,
                    "entry_number": line.entry.entry_number,
                    "entry_type": line.entry.entry_type,  # Fixed from entry_type_ar if not property
                    "description": line.description or line.entry.description,
                    "reference": (
                        f"{line.entry.reference_type} #{line.entry.reference_id}" if line.entry.reference_type else ""
                    ),
                    "debit": float(debit_val),
                    "credit": float(credit_val),
                    "balance": float(running_balance),
                    "branch_id": line.entry.branch_id,
                }
            )

        return {
            "account": account,
            "opening_balance": float(opening_balance),
            "transactions": transactions,
            "closing_balance": float(running_balance),
            "total_debit": sum(t["debit"] for t in transactions),
            "total_credit": sum(t["credit"] for t in transactions),
        }

    @staticmethod
    def get_general_ledger(date_from=None, date_to=None, branch_id=None, tenant_id=None):
        """كشف حساب عام — running balance لكل حساب مع رصيد افتتاحي.

        Bulk implementation: exactly three queries (accounts, opening aggregate,
        period lines with joined entry) regardless of account/line counts.
        """
        from sqlalchemy import func
        from sqlalchemy.orm import joinedload

        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)

        accounts = GLAccount.query.filter_by(is_header=False)
        if tenant_id is not None:
            accounts = accounts.filter_by(tenant_id=int(tenant_id))
        accounts = accounts.order_by(GLAccount.code).all()
        if not accounts:
            return []

        def _entry_filters(q):
            q = q.join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id).filter(
                GLJournalEntry.status == "posted"
            )
            if branch_id:
                q = q.filter(GLJournalEntry.branch_id == branch_id)
            if tenant_id is not None:
                q = q.filter(GLJournalEntry.tenant_id == int(tenant_id))
            return q

        opening_q = _entry_filters(
            db.session.query(
                GLJournalLine.account_id,
                func.coalesce(func.sum(GLJournalLine.debit), 0).label("debit"),
                func.coalesce(func.sum(GLJournalLine.credit), 0).label("credit"),
            )
        )
        if date_from:
            opening_q = opening_q.filter(func.date(GLJournalEntry.entry_date) < date_from)
        opening_rows = opening_q.group_by(GLJournalLine.account_id).all()
        opening_by_account = {row.account_id: (row.debit or 0, row.credit or 0) for row in opening_rows}

        lines_query = _entry_filters(GLJournalLine.query.options(joinedload(GLJournalLine.entry))).order_by(
            GLJournalLine.account_id, GLJournalEntry.entry_date, GLJournalEntry.id
        )
        if date_from:
            lines_query = lines_query.filter(func.date(GLJournalEntry.entry_date) >= date_from)
        if date_to:
            lines_query = lines_query.filter(func.date(GLJournalEntry.entry_date) <= date_to)
        all_lines = lines_query.all()

        lines_by_account: dict[int, list[GLJournalLine]] = {}
        for line in all_lines:
            lines_by_account.setdefault(line.account_id, []).append(line)

        result = []
        for account in accounts:
            opening_debit, opening_credit = opening_by_account.get(account.id, (0, 0))
            if account.type in ("asset", "expense"):
                opening_balance = opening_debit - opening_credit
            else:
                opening_balance = opening_credit - opening_debit

            running = opening_balance
            transactions = []
            for line in lines_by_account.get(account.id, []):
                d = line.debit
                c = line.credit
                if account.type in ("asset", "expense"):
                    running += d - c
                else:
                    running += c - d
                transactions.append(
                    {
                        "date": line.entry.entry_date,
                        "entry_number": line.entry.entry_number,
                        "description": line.description or line.entry.description,
                        "reference": (
                            f"{line.entry.reference_type}#{line.entry.reference_id}"
                            if line.entry.reference_type
                            else ""
                        ),
                        "debit": float(d),
                        "credit": float(c),
                        "balance": float(running),
                        "branch_id": line.entry.branch_id,
                    }
                )

            result.append(
                {
                    "account": account,
                    "account_code": account.code,
                    "account_name": account.full_name,
                    "account_type": account.type_ar,
                    "opening_balance": float(opening_balance),
                    "transactions": transactions,
                    "closing_balance": (float(running) if transactions else float(opening_balance)),
                    "total_debit": sum(t["debit"] for t in transactions),
                    "total_credit": sum(t["credit"] for t in transactions),
                }
            )

        return result

    @staticmethod
    def get_partner_ledger(partner_id, date_from=None, date_to=None, branch_id=None, tenant_id=None):
        """كشف حساب شريك (عميل/مورد) من GL حسب partner_id."""
        from sqlalchemy import func

        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)

        query = GLJournalLine.query.join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id).filter(
            GLJournalLine.partner_id == partner_id,
            GLJournalEntry.status == "posted",
        )
        if tenant_id is not None:
            query = query.filter(GLJournalEntry.tenant_id == int(tenant_id))
        if branch_id:
            query = query.filter(GLJournalEntry.branch_id == branch_id)
        if date_from:
            query = query.filter(func.date(GLJournalEntry.entry_date) >= date_from)
        if date_to:
            query = query.filter(func.date(GLJournalEntry.entry_date) <= date_to)

        lines = query.order_by(GLJournalEntry.entry_date, GLJournalEntry.id).all()

        opening_query = GLJournalLine.query.join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id).filter(
            GLJournalLine.partner_id == partner_id,
            GLJournalEntry.status == "posted",
        )
        if tenant_id is not None:
            opening_query = opening_query.filter(GLJournalEntry.tenant_id == int(tenant_id))
        if branch_id:
            opening_query = opening_query.filter(GLJournalEntry.branch_id == branch_id)
        if date_from:
            opening_query = opening_query.filter(func.date(GLJournalEntry.entry_date) < date_from)

        opening_lines = opening_query.all()
        opening_debit = sum(line.debit for line in opening_lines)
        opening_credit = sum(line.credit for line in opening_lines)
        opening_balance = opening_debit - opening_credit

        running = opening_balance
        transactions = []
        for line in lines:
            running += line.debit - line.credit
            transactions.append(
                {
                    "date": line.entry.entry_date,
                    "entry_number": line.entry.entry_number,
                    "account_code": line.account.code,
                    "account_name": line.account.full_name,
                    "description": line.description or line.entry.description,
                    "reference": (
                        f"{line.entry.reference_type}#{line.entry.reference_id}" if line.entry.reference_type else ""
                    ),
                    "debit": float(line.debit),
                    "credit": float(line.credit),
                    "balance": float(running),
                }
            )

        return {
            "partner_id": partner_id,
            "opening_balance": float(opening_balance),
            "transactions": transactions,
            "closing_balance": float(running),
            "total_debit": sum(t["debit"] for t in transactions),
            "total_credit": sum(t["credit"] for t in transactions),
        }

    @staticmethod
    def get_accounts_tree(tenant_id=None):
        """الحصول على شجرة الحسابات"""
        tenant_id = tenant_id or gl_helpers.resolve_tenant_id()
        root_query = GLAccount.query.filter_by(parent_id=None, is_active=True)
        if tenant_id is not None:
            root_query = root_query.filter_by(tenant_id=int(tenant_id))
        root_accounts = root_query.order_by(GLAccount.code).all()

        def build_tree(account):
            """بناء الشجرة بشكل متكرر"""
            return {
                "id": account.id,
                "code": account.code,
                "name": account.name,
                "name_ar": account.name_ar,
                "full_name": account.full_name,
                "type": account.type,
                "type_ar": account.type_ar,
                "is_header": account.is_header,
                "level": account.level,
                "balance": float(account.get_balance()),
                "children": [build_tree(child) for child in account.children if child.is_active],
            }

        return [build_tree(acc) for acc in root_accounts]

    @staticmethod
    def get_trial_balance(date_from=None, date_to=None, branch_id=None, tenant_id=None):
        """ميزان المراجعة - يستخدم استعلاماً مجمعاً لتحسين الأداء."""
        from decimal import Decimal

        from sqlalchemy import func, or_

        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)

        # One aggregate query, now split by the branch dimension carried on
        # every journal line. A branch-filtered caller still sees one row per
        # account; an unfiltered caller sees the account's branches separately
        # instead of a single mixed number that cannot be reconciled.
        agg_query = (
            db.session.query(
                GLJournalLine.account_id,
                GLJournalLine.branch_id,
                func.sum(GLJournalLine.debit).label("total_debit"),
                func.sum(GLJournalLine.credit).label("total_credit"),
            )
            .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
            .filter(GLJournalEntry.status == "posted")
        )
        if tenant_id is not None:
            agg_query = agg_query.filter(
                GLJournalEntry.tenant_id == int(tenant_id),
                GLJournalLine.tenant_id == int(tenant_id),
            )
        if branch_id:
            agg_query = agg_query.filter(GLJournalEntry.branch_id == branch_id)
        if date_from:
            agg_query = agg_query.filter(func.date(GLJournalEntry.entry_date) >= date_from)
        if date_to:
            agg_query = agg_query.filter(func.date(GLJournalEntry.entry_date) <= date_to)
        agg_query = agg_query.group_by(GLJournalLine.account_id, GLJournalLine.branch_id)

        account_totals = {}
        for row in agg_query.all():
            account_totals[(row.account_id, row.branch_id)] = (
                Decimal(str(row.total_debit or 0)),
                Decimal(str(row.total_credit or 0)),
            )

        posted_account_ids = {account_id for account_id, _branch in account_totals}
        accounts_query = GLAccount.query.filter(
            or_(GLAccount.is_active.is_(True), GLAccount.id.in_(posted_account_ids))
            if posted_account_ids
            else GLAccount.is_active.is_(True)
        )
        if tenant_id is not None:
            accounts_query = accounts_query.filter(GLAccount.tenant_id == int(tenant_id))
        accounts = accounts_query.order_by(GLAccount.code).all()

        result = []
        total_debit = Decimal("0")
        total_credit = Decimal("0")

        for account in accounts:
            if account.is_header:
                result.append(
                    {
                        "code": account.code,
                        "name": account.full_name,
                        "type": "header",
                        "debit": 0,
                        "credit": 0,
                        "balance": 0,
                        "level": account.level,
                        "branch_id": branch_id,
                        "is_active": account.is_active,
                    }
                )
                continue

            for (account_id, line_branch), (debit_sum, credit_sum) in account_totals.items():
                if account_id != account.id:
                    continue
                if branch_id is not None and line_branch != branch_id:
                    continue

                if debit_sum == 0 and credit_sum == 0:
                    continue

                balance = debit_sum - credit_sum

                total_debit += debit_sum
                total_credit += credit_sum

                result.append(
                    {
                        "code": account.code,
                        "name": account.full_name,
                        "type": "account",
                        "debit": float(debit_sum),
                        "credit": float(credit_sum),
                        "balance": float(balance),
                        "level": account.level,
                        "branch_id": line_branch,
                        "is_active": account.is_active,
                    }
                )

        # A trial balance that does not balance is not a report to render — it
        # is evidence of a posting defect. Refuse it instead of showing totals
        # that look plausible while the ledger is broken.
        if abs(total_debit - total_credit) > gl_helpers.balance_tolerance():
            raise ValueError(gettext(f"ميزان المراجعة غير متوازن: مدين {total_debit} ≠ دائن {total_credit}."))

        return {
            "lines": result,
            "total_debit": float(total_debit),
            "total_credit": float(total_credit),
        }

    @staticmethod
    def get_all_account_balances(start_date=None, end_date=None, as_of_date=None, branch_id=None, tenant_id=None):
        """Batch-compute balances for ALL accounts in a single aggregate query.

        Returns dict {account_id: Decimal balance}.
        Header accounts are computed by summing their (transitive) leaf children
        in Python — no extra SQL per header.
        """
        from collections import defaultdict

        from sqlalchemy import func, or_

        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)
        end = end_date or as_of_date

        # ── 1. Single aggregate query for ALL leaf balances ────────────────
        q = (
            db.session.query(
                GLJournalLine.account_id,
                func.sum(GLJournalLine.debit).label("total_debit"),
                func.sum(GLJournalLine.credit).label("total_credit"),
            )
            .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
            .filter(
                GLJournalEntry.status == "posted",
            )
        )
        if tenant_id is not None:
            q = q.filter(GLJournalEntry.tenant_id == int(tenant_id))
        if branch_id:
            q = q.filter(GLJournalEntry.branch_id == branch_id)
        if start_date is not None:
            q = q.filter(GLJournalEntry.entry_date >= start_date)
        if end is not None:
            q = q.filter(GLJournalEntry.entry_date <= end)

        debit_credit = {}
        for row in q.group_by(GLJournalLine.account_id).all():
            debit_credit[row.account_id] = (
                Decimal(str(row.total_debit or 0)),
                Decimal(str(row.total_credit or 0)),
            )

        # ── 2. Compute sign-adjusted balance for leaf accounts ─────────────
        raw_balance = {}
        for acct_id, (d, c) in debit_credit.items():
            raw_balance[acct_id] = d - c

        # ── 3. Fetch all accounts, build parent→children map ───────────────
        # An account deactivated after it was used still carries history; the
        # balance sheet must not silently drop postings made while it was live.
        posted_ids = set(debit_credit)
        accounts_q = GLAccount.query.filter(
            or_(GLAccount.is_active.is_(True), GLAccount.id.in_(posted_ids))
            if posted_ids
            else GLAccount.is_active.is_(True)
        )
        if tenant_id is not None:
            accounts_q = accounts_q.filter(GLAccount.tenant_id == int(tenant_id))
        all_accounts = accounts_q.all()

        children_map = defaultdict(list)
        acct_map = {}
        for a in all_accounts:
            acct_map[a.id] = a
            if a.parent_id is not None:
                children_map[a.parent_id].append(a.id)

        # ── 4. Compute header balances (bottom-up) ─────────────────────────
        balance_map = dict(raw_balance)
        computed = set()

        def _header_balance(acct_id):
            if acct_id in computed:
                return balance_map.get(acct_id, Decimal("0"))
            computed.add(acct_id)
            acct = acct_map.get(acct_id)
            if acct is None:
                return Decimal("0")  # pragma: no cover - unreachable: ids always come from acct_map
            if not acct.is_header:
                return balance_map.get(acct_id, Decimal("0"))
            total = Decimal("0")
            for child_id in children_map.get(acct_id, []):
                total += _header_balance(child_id)
            balance_map[acct_id] = total
            return total

        for a in all_accounts:
            if a.is_header:
                _header_balance(a.id)

        # Apply sign convention for non-asset/expense accounts
        for a in all_accounts:
            if a.id in balance_map and not a.is_header and a.type in ("liability", "equity", "revenue"):
                balance_map[a.id] = -balance_map[a.id]

        return balance_map

    @staticmethod
    def get_account_code_for_concept(concept_code, branch_id=None, tenant_id=None):
        """Resolve GL account code for a concept — mapping only, no fallback."""
        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)
        if tenant_id:
            account = resolve_gl_account(
                tenant_id=int(tenant_id),
                concept_code=concept_code,
                branch_id=branch_id,
            )
            if account:
                return account.code
            raise GLMappingError(
                tenant_id=int(tenant_id),
                concept_code=concept_code,
                branch_id=branch_id,
                issue=f"No GL account mapping for concept {concept_code}.",
            )
        raise GLMappingError(
            tenant_id=tenant_id or 0,
            concept_code=concept_code,
            branch_id=branch_id,
            issue=f"No tenant to resolve concept {concept_code}.",
        )

    @staticmethod
    def get_payment_credit_account(payment_method, branch_id=None, tenant_id=None):
        """حساب الدائن عند الصرف (خروج نقدية)."""
        m = (payment_method or "").strip().lower()
        if m == "cash":
            return GLService.get_default_liquidity_account("cash", branch_id=branch_id, tenant_id=tenant_id)
        if m in ("bank_transfer", "card", "bank"):
            return GLService.get_default_liquidity_account("bank", branch_id=branch_id, tenant_id=tenant_id)
        if m == "cheque":
            return GLService.get_account_code_for_concept(
                "DEFERRED_CHEQUES_PAYABLE",
                branch_id=branch_id,
                tenant_id=tenant_id,
            )
        return GLService.get_default_liquidity_account("cash", branch_id=branch_id, tenant_id=tenant_id)

    @staticmethod
    def _reconciliation_concept_balance(concept_code, tenant_id=None, branch_id=None):
        """Balance of the tenant's control account for a GL concept.

        One contract in both modes. The account is the one the tenant's
        mapping names for the concept - 1130/2110 for AR/AP - and never a
        hardcoded sub-account that only one of the two modes read (1131 and
        2111), which made the same reconciliation report a different number
        depending on the flag.

        This is a read-only probe, not a posting, so it never refuses to
        produce a report: a concept the tenant has not mapped - or a
        concept nobody knows - reconciles to zero instead of raising.
        """
        from decimal import Decimal

        from sqlalchemy import func

        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)
        concept = str(concept_code or "").strip().upper()
        meta = GL_CONCEPT_REGISTRY.get(concept)
        if not meta:
            # An unknown concept reconciles to nothing.
            return Decimal("0")
        # The account the concept owns in the tenant's chart. It is what the
        # mapping names by default, and it is what the legacy path resolves
        # when the mapping is not in play - so both modes read the same
        # control account.
        registry_code = meta.get("legacy_code")
        acc = GLService._resolve_report_account(
            concept,
            tenant_id=tenant_id,
            branch_id=branch_id,
            legacy_code=registry_code,
        )
        if not acc:
            return Decimal("0")
        q = (
            db.session.query(
                func.coalesce(func.sum(GLJournalLine.debit), 0) - func.coalesce(func.sum(GLJournalLine.credit), 0)
            )
            .join(GLJournalEntry, GLJournalLine.entry_id == GLJournalEntry.id)
            .filter(
                GLJournalLine.account_id == acc.id,
                GLJournalEntry.status == "posted",
            )
        )
        if tenant_id is not None:
            q = q.filter(GLJournalEntry.tenant_id == int(tenant_id))
        if branch_id:
            q = q.filter(GLJournalEntry.branch_id == branch_id)
        return Decimal(str(q.scalar() or 0))

    @staticmethod
    def reconciliation_check(tenant_id=None, branch_id=None):
        """مقارنة أرصدة GL مع الأرصدة الدفترية — للكشف عن الانحرافات."""
        from decimal import Decimal

        tenant_id = tenant_id or gl_helpers.resolve_tenant_id(branch_id=branch_id)

        # Signed on both sides. Taking abs() here hid the sign of a debit-balance
        # customer (a prepayment) and of a credit-balance supplier, so a real
        # divergence could present as a match.
        gl_ar = GLService._reconciliation_concept_balance("AR", tenant_id=tenant_id, branch_id=branch_id)
        gl_ap = GLService._reconciliation_concept_balance("AP", tenant_id=tenant_id, branch_id=branch_id)

        from models import Customer, Purchase, Sale, Supplier

        customers = (
            Customer.query.filter_by(is_active=True)
            if not tenant_id
            else Customer.query.filter_by(tenant_id=int(tenant_id), is_active=True)
        )
        if branch_id:
            # Customer rows carry no branch column: scope the sub-ledger by the
            # documents that created the receivable in the requested branch.
            customer_ids = Sale.query.filter(Sale.branch_id == branch_id)
            if tenant_id is not None:
                customer_ids = customer_ids.filter(Sale.tenant_id == int(tenant_id))
            customers = customers.filter(
                Customer.id.in_([row[0] for row in customer_ids.with_entities(Sale.customer_id).distinct().all()])
            )
        # Customer.balance is credit-positive (a prepayment); GL AR is
        # debit-positive. Convert the sub-ledger to the GL sign before comparing.
        total_customer_balance = -sum(Decimal(str(c.balance or 0)) for c in customers.all())
        suppliers = (
            Supplier.query.filter_by(is_active=True)
            if not tenant_id
            else Supplier.query.filter_by(tenant_id=int(tenant_id), is_active=True)
        )
        if branch_id:
            supplier_ids = Purchase.query.filter(Purchase.branch_id == branch_id)
            if tenant_id is not None:
                supplier_ids = supplier_ids.filter(Purchase.tenant_id == int(tenant_id))
            suppliers = suppliers.filter(
                Supplier.id.in_([row[0] for row in supplier_ids.with_entities(Purchase.supplier_id).distinct().all()])
            )
        # Supplier.get_balance_base() is the amount owed (credit-positive),
        # while GL AP is debit-minus-credit; put both on the same signed axis.
        total_supplier_balance = -sum(Decimal(str(s.get_balance_base())) for s in suppliers.all())

        return {
            "tenant_id": tenant_id,
            "ar_gl_balance": float(gl_ar),
            "ar_subledger_balance": float(total_customer_balance),
            "ar_difference": float(gl_ar - total_customer_balance),
            "ap_gl_balance": float(gl_ap),
            "ap_subledger_balance": float(total_supplier_balance),
            "ap_difference": float(gl_ap - total_supplier_balance),
        }

    # Read-model queries relocated from routes/ledger.py
    @staticmethod
    def list_active_accounts():
        """Active GL accounts ordered by code (ledger index)."""
        from utils.gl_tenant import scope_gl_accounts

        return scope_gl_accounts(GLAccount.query.filter_by(is_active=True)).order_by(GLAccount.code).all()

    @staticmethod
    def get_scoped_account_or_404(account_id):
        from utils.gl_tenant import scope_gl_accounts

        return scope_gl_accounts(GLAccount.query.filter_by(id=account_id)).first_or_404()

    @staticmethod
    def paginate_journal_entries(branch_id=None, page=1, per_page=50):
        from sqlalchemy import desc

        from utils.gl_tenant import scope_journal_entries

        query = scope_journal_entries(GLJournalEntry.query)
        if branch_id:
            query = query.filter(GLJournalEntry.branch_id == branch_id)
        return query.order_by(desc(GLJournalEntry.entry_date)).paginate(page=page, per_page=per_page, error_out=False)

    @staticmethod
    def get_gl_period(tenant_id, year, month):
        from models.gl import GLPeriod

        return GLPeriod.query.filter_by(tenant_id=tenant_id, year=year, month=month).first()

    @staticmethod
    def list_gl_periods(tenant_id, limit=24):
        from models.gl import GLPeriod

        return (
            GLPeriod.query.filter_by(tenant_id=tenant_id)
            .order_by(GLPeriod.year.desc(), GLPeriod.month.desc())
            .limit(limit)
            .all()
        )

    @staticmethod
    def _account_balances(tid, account_ids, date_from=None, date_to=None, branch_id=None):
        """Sum debit/credit for every account in ``account_ids`` using ONE query.

        The statements previously issued two ``SUM()`` queries per GL account
        (~320 round-trips for a full balance sheet) because each account was
        filtered inside a Python loop. Grouping once by ``account_id`` collapses
        that to a single scan.

        The date predicates are applied directly to ``entry_date`` rather than
        through ``func.date(entry_date)``: wrapping the column in a function
        makes the predicate non-sargable and stops it using the entry-date
        indexes.
        """
        from sqlalchemy import func

        if not account_ids:
            return {}

        query = (
            db.session.query(
                GLJournalLine.account_id,
                func.coalesce(func.sum(GLJournalLine.debit), 0),
                func.coalesce(func.sum(GLJournalLine.credit), 0),
            )
            .join(GLJournalEntry, GLJournalEntry.id == GLJournalLine.entry_id)
            .filter(GLJournalLine.account_id.in_(account_ids))
        )
        if tid is not None:
            query = query.filter(GLJournalEntry.tenant_id == tid)
        if date_from:
            query = query.filter(GLJournalEntry.entry_date >= date_from)
        if date_to:
            query = query.filter(GLJournalEntry.entry_date <= date_to)
        if branch_id:
            query = query.filter(GLJournalEntry.branch_id == branch_id)

        return {
            row[0]: (row[1] or Decimal("0"), row[2] or Decimal("0")) for row in query.group_by(GLJournalLine.account_id)
        }

    @staticmethod
    def _labelled_balances(accounts, balances, normal):
        """Map accounts to ``{label: amount}``, keeping every balance.

        ``label`` is the account name so the statement templates keep their
        ``for name, amount in ....items()`` contract, but two accounts sharing a
        name (routine for branch-scoped accounts such as ``1110-B3``, and
        possible for any tenant-authored duplicate) previously overwrote each
        other in the dict and one balance vanished from the statement. A
        colliding label is disambiguated with the account code.

        ``normal`` is ``+1`` for debit-normal balances and ``-1`` for
        credit-normal ones.
        """
        labelled: dict[str, float] = {}
        used: set[str] = set()
        try:
            from flask_babel import get_locale

            lang = str(get_locale() or "ar")[:2]
        except Exception:
            lang = "ar"
        for acc in accounts:
            debit, credit = balances.get(acc.id, (Decimal("0"), Decimal("0")))
            amount = (debit - credit) * normal
            if not amount:
                continue
            name_ar = getattr(acc, "name_ar", None)
            label = name_ar if lang != "en" and name_ar else acc.name
            if label in used:
                label = f"{label} ({acc.code})"
            used.add(label)
            labelled[label] = float(amount)
        return labelled

    @staticmethod
    def build_income_statement(tid, date_from, date_to, branch_id):
        """Per-account revenue/expense balances for the income statement."""
        from utils.gl_tenant import scope_gl_accounts

        revenue_accounts = scope_gl_accounts(GLAccount.query.filter(GLAccount.type == "revenue")).all()
        expense_accounts = scope_gl_accounts(GLAccount.query.filter(GLAccount.type == "expense")).all()

        balances = GLService._account_balances(
            tid,
            [acc.id for acc in (*revenue_accounts, *expense_accounts)],
            date_from=date_from,
            date_to=date_to,
            branch_id=branch_id,
        )

        revenues = GLService._labelled_balances(revenue_accounts, balances, normal=-1)
        expenses = GLService._labelled_balances(expense_accounts, balances, normal=1)

        total_revenue = sum(Decimal(str(v)) for v in revenues.values())
        total_expense = sum(Decimal(str(v)) for v in expenses.values())

        return {
            "revenues": revenues,
            "expenses": expenses,
            "total_revenue": total_revenue,
            "total_expense": total_expense,
            "net_profit": total_revenue - total_expense,
        }

    @staticmethod
    def build_balance_sheet(tid, branch_id, date_to):
        """Asset/liability/equity balances plus period net profit."""
        from utils.gl_tenant import scope_gl_accounts

        assets = {}
        liabilities = {}
        equity = {}

        asset_accounts = scope_gl_accounts(GLAccount.query.filter(GLAccount.type == "asset")).all()
        liability_accounts = scope_gl_accounts(GLAccount.query.filter(GLAccount.type == "liability")).all()
        equity_accounts = scope_gl_accounts(GLAccount.query.filter(GLAccount.type == "equity")).all()

        # Revenue/expense for the period, retained earnings section.
        revenue_accounts = scope_gl_accounts(GLAccount.query.filter(GLAccount.code.like("4%"))).all()
        expense_accounts = scope_gl_accounts(GLAccount.query.filter(GLAccount.code.like("5%"))).all()
        expense_accounts = expense_accounts + scope_gl_accounts(GLAccount.query.filter(GLAccount.code.like("6%"))).all()

        # One grouped scan covers every section, including the period P&L totals
        # that previously ran their own two queries per account.
        balances = GLService._account_balances(
            tid,
            [
                acc.id
                for acc in (
                    *asset_accounts,
                    *liability_accounts,
                    *equity_accounts,
                    *revenue_accounts,
                    *expense_accounts,
                )
            ],
            date_to=date_to,
            branch_id=branch_id,
        )

        assets = GLService._labelled_balances(asset_accounts, balances, normal=1)
        liabilities = GLService._labelled_balances(liability_accounts, balances, normal=-1)
        equity = GLService._labelled_balances(equity_accounts, balances, normal=-1)

        total_assets = sum(Decimal(str(v)) for v in assets.values())
        total_liabilities = sum(Decimal(str(v)) for v in liabilities.values())
        total_equity = sum(Decimal(str(v)) for v in equity.values())

        def _period_total(accounts, normal):
            total = Decimal("0")
            for acc in accounts:
                debit, credit = balances.get(acc.id, (Decimal("0"), Decimal("0")))
                total += (debit - credit) * normal
            return total

        total_revenue_period = _period_total(revenue_accounts, normal=-1)
        total_expense_period = _period_total(expense_accounts, normal=1)
        net_profit_period = total_revenue_period - total_expense_period

        if net_profit_period != 0:
            equity[gettext("الأرباح المبقاة (صافي الربح التراكمي)")] = float(net_profit_period)
            total_equity += net_profit_period

        return {
            "assets": assets,
            "liabilities": liabilities,
            "equity": equity,
            "total_assets": total_assets,
            "total_liabilities": total_liabilities,
            "total_equity": total_equity,
        }

    @staticmethod
    def count_active_tenants():
        from models.tenant import Tenant

        return Tenant.query.filter_by(is_active=True).count()

    @staticmethod
    def list_postable_accounts():
        from utils.gl_tenant import scope_gl_accounts

        return (
            scope_gl_accounts(GLAccount.query.filter_by(is_active=True, is_header=False)).order_by(GLAccount.code).all()
        )

    @staticmethod
    def get_entry_or_404(entry_id):
        from utils.gl_tenant import gl_entry_query

        return gl_entry_query().filter_by(id=entry_id).first_or_404()

    @staticmethod
    def search_accounts(query_text):
        from utils.gl_tenant import scope_gl_accounts

        return (
            scope_gl_accounts(
                GLAccount.query.filter(
                    GLAccount.is_active,
                    GLAccount.is_header.is_(False),
                    db.or_(
                        GLAccount.code.ilike(f"%{query_text}%"),
                        GLAccount.name.ilike(f"%{query_text}%"),
                        GLAccount.name_ar.ilike(f"%{query_text}%"),
                    ),
                )
            )
            .order_by(GLAccount.code)
            .limit(20)
            .all()
        )

    @staticmethod
    def get_admin_dashboard_stats():
        """Counts and lists powering the ledger admin dashboard."""
        from models import Cheque, PaymentVault
        from utils.gl_tenant import gl_account_query, gl_entry_query, scoped_model_query
        from utils.tenanting import tenant_query

        stats: dict[str, Any] = {}

        def _accounts():
            return gl_account_query()

        def _entries():
            return gl_entry_query()

        stats["total_accounts"] = _accounts().count()
        stats["active_accounts"] = _accounts().filter_by(is_active=True).count()
        stats["total_entries"] = _entries().count()
        stats["posted_entries"] = _entries().filter_by(status="posted").count()

        _all_balances = GLService.get_all_account_balances()

        cash_accounts = _accounts().filter(GLAccount.code.like("11%")).all()
        stats["total_cash"] = sum(_all_balances.get(a.id, 0) for a in cash_accounts)

        stats["recent_entries"] = _entries().order_by(GLJournalEntry.created_at.desc()).limit(10).all()

        high_balance_accounts = []
        for account in _accounts().filter_by(is_active=True, is_header=False).all():
            balance = _all_balances.get(account.id, 0)
            if abs(balance) > 1000:
                high_balance_accounts.append({"account": account, "balance": balance})

        high_balance_accounts.sort(key=lambda x: abs(x["balance"]), reverse=True)
        stats["high_balance_accounts"] = high_balance_accounts

        stats["total_cheques"] = tenant_query(Cheque).count()
        stats["pending_cheques"] = tenant_query(Cheque).filter_by(status="pending").count()
        stats["cleared_cheques"] = tenant_query(Cheque).filter_by(status="cleared").count()

        stats["total_vaults"] = scoped_model_query(PaymentVault).count()
        stats["active_vaults"] = scoped_model_query(PaymentVault).filter_by(is_locked=False).count()

        return stats

    @staticmethod
    def list_all_accounts():
        from utils.gl_tenant import gl_account_query

        return gl_account_query().order_by(GLAccount.code).all()

    @staticmethod
    def find_account_by_code(code):
        from utils.gl_tenant import gl_account_query

        return gl_account_query().filter_by(code=code).first()

    @staticmethod
    def find_account_by_id(account_id):
        from utils.gl_tenant import gl_account_query

        return gl_account_query().filter_by(id=account_id).first()

    @staticmethod
    def list_header_accounts():
        from utils.gl_tenant import gl_account_query

        return gl_account_query().filter_by(is_header=True).order_by(GLAccount.code).all()

    @staticmethod
    def list_payment_vaults():
        from models import PaymentVault
        from utils.gl_tenant import scoped_model_query

        return scoped_model_query(PaymentVault).all()

    @staticmethod
    def paginate_all_entries(page, per_page=20):
        from utils.gl_tenant import gl_entry_query

        return (
            gl_entry_query()
            .order_by(GLJournalEntry.created_at.desc())
            .paginate(page=page, per_page=per_page, error_out=False)
        )

    @staticmethod
    def list_leaf_accounts_ordered(account_type=None):
        """Active non-header accounts ordered by code; optionally by type."""
        from utils.gl_tenant import gl_account_query

        if account_type is not None:
            return (
                gl_account_query()
                .filter_by(type=account_type, is_active=True, is_header=False)
                .order_by(GLAccount.code)
                .all()
            )
        return gl_account_query().filter_by(is_active=True, is_header=False).order_by(GLAccount.code).all()

    @staticmethod
    def list_active_budgets(tenant_id, branch_id=None):
        from models import Budget

        budget_query = Budget.query.filter_by(tenant_id=tenant_id, status="active")
        if branch_id:
            budget_query = budget_query.filter_by(branch_id=branch_id)
        return budget_query.all()


class FiscalYearService:
    """Fiscal year closing — validates all periods are closed, computes P&L,
    generates year-end closing entries into Retained Earnings, and locks
    the closed fiscal year."""

    RETAINED_EARNINGS_CODE = "3200"

    @staticmethod
    def get_fiscal_year_months(tenant_id, fiscal_year):
        """Return the 12 (year, month) tuples that comprise *fiscal_year*.

        Uses ``Tenant.fiscal_year_start`` (1-12) to determine the mapping.
        For example, if ``fiscal_year_start=7`` then fiscal year 2025
        covers Jul-2025 through Jun-2026.
        """
        from models.tenant import Tenant

        tenant = db.session.get(Tenant, int(tenant_id))
        start_month = getattr(tenant, "fiscal_year_start", 1) or 1
        months = []
        for offset in range(12):
            m = ((start_month - 1 + offset) % 12) + 1
            y = fiscal_year + (1 if m < start_month else 0)
            months.append((y, m))
        return months

    @staticmethod
    def validate_periods_closed(tenant_id, fiscal_year):
        """Return list of (year, month) tuples that are NOT yet closed.

        Raises ``ValueError`` if any periods are still open.
        """
        from models.gl import GLPeriod

        months = FiscalYearService.get_fiscal_year_months(tenant_id, fiscal_year)
        open_periods = []
        for y, m in months:
            period = GLPeriod.query.filter_by(tenant_id=int(tenant_id), year=y, month=m).first()
            if not period or not period.is_closed:
                open_periods.append((y, m))
        if open_periods:
            labels = ", ".join(f"{y}-{m:02d}" for y, m in open_periods)
            raise ValueError(gettext(f"لا يمكن إغلاق السنة المالية: الأيام غير المقفلة: {labels}"))
        return open_periods

    @staticmethod
    def calculate_pl_balance(tenant_id, fiscal_year, user_id=None):
        """Compute net income/loss for the given fiscal year.

        Returns a dict with ``total_revenue``, ``total_expense``,
        ``net_income``, and a ``lines`` list of per-account balances
        suitable for building the closing journal entry.
        """
        months = FiscalYearService.get_fiscal_year_months(tenant_id, fiscal_year)
        first_year, first_month = months[0]
        last_year, last_month = months[-1]

        start_date = datetime(first_year, first_month, 1, tzinfo=UTC)
        # GLAccount.get_balance() uses an INCLUSIVE <= end filter. Make the
        # bound one microsecond before the first instant of the next fiscal
        # year for BOTH December and non-December year-ends. The old split
        # put the closing entry itself inside the next P&L window whenever
        # the year did not end in December.
        next_year = last_year + (1 if last_month == 12 else 0)
        next_month = (last_month % 12) + 1
        end_date = datetime(next_year, next_month, 1, tzinfo=UTC) - timedelta(microseconds=1)

        pl_accounts = (
            GLAccount.query.filter(
                GLAccount.tenant_id == int(tenant_id),
                GLAccount.type.in_(["revenue", "expense"]),
                GLAccount.is_active.is_(True),
                GLAccount.is_header.is_(False),
            )
            .order_by(GLAccount.code)
            .all()
        )

        total_revenue = Decimal("0")
        total_expense = Decimal("0")
        lines = []
        for acct in pl_accounts:
            # Closing entries zero P&L into retained earnings on day 1 of the
            # new year; including the PRIOR year's closing entry here would
            # report it as this year's revenue/expense and corrupt retained
            # earnings on sequential closes.
            bal = acct.get_balance(
                start_date=start_date,
                end_date=end_date,
                exclude_reference_types=("closing", "closing_reversal"),
            )
            if bal == 0:
                continue
            lines.append(
                {
                    "account_id": acct.id,
                    "account_code": acct.code,
                    "account_type": acct.type,
                    "balance": bal,
                }
            )
            if acct.type == "revenue":
                total_revenue += bal
            else:
                total_expense += bal

        # Both totals use the signed balance from get_balance() (normal credit
        # for revenue, normal debit for expense), never abs(): a revenue account
        # with a debit balance is a negative contribution to income, not extra
        # income. The closing legs below carry the opposite sign, so
        # net_income is the negated sum of those signed closing balances.
        signed_closing_balances = [
            -item["balance"] if item["account_type"] == "revenue" else item["balance"] for item in lines
        ]
        net_income = -sum(signed_closing_balances, Decimal("0"))
        return {
            "fiscal_year": fiscal_year,
            "start_date": start_date,
            "end_date": end_date,
            "total_revenue": total_revenue,
            "total_expense": total_expense,
            "net_income": net_income,
            "lines": lines,
        }

    @staticmethod
    def close_fiscal_year(tenant_id, fiscal_year, user_id=None):
        """Execute the full year-end closing procedure.

        Steps:
          1. Validate all 12 periods are closed.
          2. Compute net P&L balance.
          3. Create a closing journal entry zeroing P&L → Retained Earnings.
          4. Lock all periods (redundant safety) and mark fiscal year done.

        Returns the closing ``GLJournalEntry``.
        """
        from services.gl_posting import post_or_fail

        # A repeat call must not post the whole closing entry again: periods
        # stay closed after the first run, and a balanced duplicate still
        # passes every check while doubling retained earnings.
        already_closed = GLJournalEntry.query.filter_by(
            tenant_id=int(tenant_id),
            reference_type="closing",
            reference_id=int(fiscal_year),
            is_posted=True,
        ).first()
        if already_closed is not None:
            raise ValueError(gettext(f"السنة المالية {fiscal_year} مُقفلة بالفعل."))

        FiscalYearService.validate_periods_closed(tenant_id, fiscal_year)
        pl = FiscalYearService.calculate_pl_balance(tenant_id, fiscal_year, user_id=user_id)

        if not pl["lines"]:
            raise ValueError(gettext("لا توجد حسابات إيرادات أو مصروفات لإغلاقها."))

        # The closing entry is dated the first day of the new fiscal year:
        # all twelve periods of ``fiscal_year`` are closed by precondition,
        # so posting inside them is refused by ``assert_period_open``. The
        # new year is open by definition - and the entry stands on it before
        # any posting for the new year is allowed through.
        months = FiscalYearService.get_fiscal_year_months(tenant_id, fiscal_year)
        last_year, last_month = months[-1]
        closing_date = datetime(
            last_year + (1 if last_month == 12 else 0),
            (last_month % 12) + 1,
            1,
            tzinfo=UTC,
        )
        # The retained-earnings account comes from the tenant's GL mapping,
        # not from a hardcoded chart code. A close without a configured mapping
        # is a configuration error: the legacy account-code fallback would post
        # to an account the tenant never approved.
        try:
            retained_code = GLService.get_account_code_for_concept(
                "RETAINED_EARNINGS",
                tenant_id=tenant_id,
            )
        except GLMappingError as exc:
            raise ValueError(
                gettext(
                    "إغلاق السنة المالية يتطلب ENABLE_DYNAMIC_GL_MAPPING وتعيين حساب أرباح المرحلة "
                    "(RETAINED_EARNINGS) في دليل الحسابات. "
                )
            ) from exc
        retained_acct = GLAccount.query.filter_by(tenant_id=int(tenant_id), code=retained_code).first()
        if not retained_acct:
            raise ValueError(gettext(f"حساب أرباح المرحلة ({retained_code}) غير موجود في دليل الحسابات."))

        gl_lines = []
        closing_checks = []
        for item in pl["lines"]:
            bal = item["balance"]
            acct_code = item["account_code"]
            if item["account_type"] == "revenue":
                # Signed balance, not abs(): a debit-balance revenue account
                # must be CREDITED to bring it back to zero.
                debit = max(bal, Decimal("0"))
                credit = max(-bal, Decimal("0"))
                concept = "REVENUE_CLOSING"
                description = f"إقفال إيرادات - {fiscal_year}"
            else:
                # Expense has normal debit balance; a credit-balance expense
                # is closed with a debit instead.
                debit = max(-bal, Decimal("0"))
                credit = max(bal, Decimal("0"))
                concept = "EXPENSE_CLOSING"
                description = f"إقفال مصروفات - {fiscal_year}"
            if debit == 0 and credit == 0:
                continue
            closing_checks.append((acct_code, bal, item["account_type"], debit, credit))
            gl_lines.append(
                {
                    "account": acct_code,
                    "concept_code": concept,
                    "explicit_account_allowed": True,
                    "debit": debit,
                    "credit": credit,
                    "description": description,
                }
            )

        # Balanced plug to Retained Earnings: the P&L closing legs contribute
        # net_income of debits, so the retained-earnings leg contributes the
        # opposite side of the same amount.
        net = pl["net_income"]
        if net >= 0:
            gl_lines.append(
                {
                    "account": retained_acct.code,
                    "concept_code": "RETAINED_EARNINGS",
                    "debit": Decimal("0"),
                    "credit": net,
                    "description": f"أرباح المرحلة - {fiscal_year}",
                }
            )
        else:
            gl_lines.append(
                {
                    "account": retained_acct.code,
                    "concept_code": "RETAINED_EARNINGS",
                    "debit": -net,
                    "credit": Decimal("0"),
                    "description": f"خسائر المرحلة - {fiscal_year}",
                }
            )

        # The closing month belongs to the NEW fiscal year. It must be open —
        # posting into a locked period is what allow_closed_period used to hide.
        gl_helpers.assert_period_open(closing_date, tenant_id)

        closing_entry = post_or_fail(
            gl_lines,
            description=f"إقفال السنة المالية {fiscal_year}",
            reference_type="closing",
            reference_id=int(fiscal_year),
            date=closing_date,
            user_id=user_id,
            tenant_id=tenant_id,
            idempotency_key=f"fy-close:{tenant_id}:{fiscal_year}",
        )

        # Every P&L account closed above must now carry a zero balance. Check
        # the legs that were actually posted: an unbalanced close is a broken
        # close even when the entry itself passed the posting gateway.
        for check_code, bal, account_type, debit, credit in closing_checks:
            remaining = bal - debit + credit if account_type == "revenue" else bal + debit - credit
            if abs(remaining) > gl_helpers.balance_tolerance():
                raise ValueError(gettext(f"إقفال السنة المالية لم يُصفر حساب {check_code}: المتبقي {remaining}."))

        # Lock all periods for the fiscal year (redundant safety)
        months = FiscalYearService.get_fiscal_year_months(tenant_id, fiscal_year)
        for y, m in months:
            period = GLPeriod.query.filter_by(tenant_id=int(tenant_id), year=y, month=m).first()
            if period and not period.is_closed:
                period.is_closed = True
                period.closed_at = datetime.now(UTC)
                period.closed_by = user_id
        db.session.flush()

        return closing_entry

    @staticmethod
    def has_posted_closing_entry(tenant_id, fiscal_year):
        """Whether a posted year-end closing entry exists for this FY.

        A closing reversal carries its own reference type, so it is not
        confused with the original close here.
        """
        entry = (
            GLJournalEntry.query.filter_by(
                tenant_id=int(tenant_id),
                reference_type="closing",
                reference_id=int(fiscal_year),
                status="posted",
            )
            .filter(GLJournalEntry.is_reversed.is_(False))
            .first()
        )
        return isinstance(entry, GLJournalEntry)
