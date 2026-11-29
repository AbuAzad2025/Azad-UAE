"""Dynamic GL account resolver for Phase 1J.

The resolver is fail-closed: ENABLE_DYNAMIC_GL_MAPPING defaults to enabled, and
an explicit opt-out is logged loudly at the boundary. ``resolve_gl_account``
resolves a GL concept to a tenant-owned, active, postable GLAccount or raises
GLMappingError. Posting callers must refuse a ``None`` result instead of
falling back to a hardcoded account code.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import cast

from flask import current_app, has_app_context
from sqlalchemy import text

from config import Config
from extensions import db
from models._constants import GL_CONCEPT_BANK, GL_CONCEPT_CASH, VALID_GL_CONCEPT_CODES
from models.gl import GLAccount, GLAccountMapping

logger = logging.getLogger(__name__)


@dataclass
class GLMappingError(RuntimeError):
    """Raised when dynamic GL concept resolution cannot safely resolve."""

    tenant_id: int
    concept_code: str
    branch_id: int | None
    issue: str

    def __post_init__(self) -> None:
        RuntimeError.__init__(self, self.message)

    @property
    def message(self) -> str:
        return (
            "GL mapping error: "
            f"tenant_id={self.tenant_id}, "
            f"concept_code={self.concept_code}, "
            f"branch_id={self.branch_id}, "
            f"issue={self.issue}"
        )


def is_dynamic_gl_mapping_enabled(config: object | None = None) -> bool:
    """Return the effective dynamic GL mapping feature flag value.

    The default is ``True``: a missing/typo'd flag must fail closed to the
    mapping rail (a refusal), never reopen the legacy account-code fallback.
    Only an explicit ``False`` disables it, and that is logged loudly at the
    resolver boundary below.
    """
    if config is not None:
        if hasattr(config, "get"):
            return bool(config.get("ENABLE_DYNAMIC_GL_MAPPING", True))
        return bool(getattr(config, "ENABLE_DYNAMIC_GL_MAPPING", True))

    if has_app_context():
        return bool(current_app.config.get("ENABLE_DYNAMIC_GL_MAPPING", True))

    return bool(getattr(Config, "ENABLE_DYNAMIC_GL_MAPPING", True))


def resolve_gl_account(
    tenant_id: int,
    concept_code: str,
    branch_id: int | None = None,
) -> GLAccount | None:
    """Resolve a concept to GLAccount only when dynamic mapping is enabled.

    Returns ``None`` only when ENABLE_DYNAMIC_GL_MAPPING is explicitly false.
    Callers must refuse that fallback rather than post to a hardcoded account:
    a missing mapping is a refusal, not a licence to guess.

    Raises:
        GLMappingError: when the mapping or mapped account is missing/invalid.
    """
    if not is_dynamic_gl_mapping_enabled():
        logger.error(
            "ENABLE_DYNAMIC_GL_MAPPING is explicitly disabled: GL concept %s for tenant %s "
            "is NOT being resolved; posting callers must refuse the legacy fallback",
            concept_code,
            tenant_id,
        )
        return None

    return _resolve_dynamic_gl_account(
        tenant_id=tenant_id,
        concept_code=concept_code,
        branch_id=branch_id,
    )


def _resolve_dynamic_gl_account(
    tenant_id: int,
    concept_code: str,
    branch_id: int | None = None,
) -> GLAccount:
    """Resolve using GLAccountMapping after feature-flag gating."""
    normalized_concept = _normalize_concept_code(
        tenant_id=tenant_id,
        concept_code=concept_code,
        branch_id=branch_id,
    )
    mapping = _find_active_mapping(
        tenant_id=tenant_id,
        concept_code=normalized_concept,
        branch_id=branch_id,
    )
    if mapping is None:
        _raise_missing_or_inactive_mapping(
            tenant_id=tenant_id,
            concept_code=normalized_concept,
            branch_id=branch_id,
        )

    assert mapping is not None
    return _validated_account(
        mapping=mapping,
        tenant_id=tenant_id,
        concept_code=normalized_concept,
        branch_id=branch_id,
    )


def _normalize_concept_code(
    tenant_id: int,
    concept_code: str,
    branch_id: int | None,
) -> str:
    normalized = str(concept_code or "").strip().upper()
    if normalized not in VALID_GL_CONCEPT_CODES:
        raise GLMappingError(
            tenant_id=tenant_id,
            concept_code=normalized,
            branch_id=branch_id,
            issue="Unknown GL concept code.",
        )
    return normalized


def _find_active_mapping(
    tenant_id: int,
    concept_code: str,
    branch_id: int | None = None,
) -> GLAccountMapping | None:
    if branch_id is not None:
        branch_mapping = _one_or_error(
            GLAccountMapping.query.filter_by(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=branch_id,
                is_active=True,
            ).all(),
            tenant_id=tenant_id,
            concept_code=concept_code,
            branch_id=branch_id,
            scope="branch override",
        )
        if branch_mapping is not None:
            return branch_mapping

    return _one_or_error(
        GLAccountMapping.query.filter_by(
            tenant_id=tenant_id,
            concept_code=concept_code,
            branch_id=None,
            is_active=True,
        ).all(),
        tenant_id=tenant_id,
        concept_code=concept_code,
        branch_id=None,
        scope="tenant default",
    )


def _one_or_error(
    mappings: list[GLAccountMapping],
    tenant_id: int,
    concept_code: str,
    branch_id: int | None,
    scope: str,
) -> GLAccountMapping | None:
    if len(mappings) > 1:
        raise GLMappingError(
            tenant_id=tenant_id,
            concept_code=concept_code,
            branch_id=branch_id,
            issue=f"Duplicate active {scope} mappings exist.",
        )
    return mappings[0] if mappings else None


def _raise_missing_or_inactive_mapping(
    tenant_id: int,
    concept_code: str,
    branch_id: int | None,
) -> None:
    inactive_query = GLAccountMapping.query.filter_by(
        tenant_id=tenant_id,
        concept_code=concept_code,
        is_active=False,
    )
    if branch_id is not None:
        inactive_branch = inactive_query.filter_by(branch_id=branch_id).first()
        if inactive_branch is not None:
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=branch_id,
                issue="Branch override mapping exists but is inactive.",
            )

    inactive_default = inactive_query.filter_by(branch_id=None).first()
    if inactive_default is not None:
        raise GLMappingError(
            tenant_id=tenant_id,
            concept_code=concept_code,
            branch_id=branch_id,
            issue="Tenant-level mapping exists but is inactive.",
        )

    raise GLMappingError(
        tenant_id=tenant_id,
        concept_code=concept_code,
        branch_id=branch_id,
        issue="No active GL account mapping exists for this concept.",
    )


def _get_related(model, primary_key):
    """Explicit primary-key load (never a lazy relationship traversal)."""
    return db.session.get(model, primary_key)


def _validated_account(
    mapping: GLAccountMapping,
    tenant_id: int,
    concept_code: str,
    branch_id: int | None,
) -> GLAccount:
    """Validate the account a mapping points at without lazy relationship loads.

    ``mapping.branch`` and ``mapping.gl_account`` are lazy relationships: reading
    them emits a SELECT through the ORM session, which is unsafe during a flush
    (the mapper event may be running while the session is mid-write). Both rows
    are fetched explicitly by primary key instead, which keeps the fail-fast
    checks identical and never triggers an implicit relationship load.
    """
    from models import Branch  # local import: avoid a module-level model cycle

    if mapping.branch_id is not None:
        branch = _get_related(Branch, mapping.branch_id)
        if branch is None:
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=branch_id,
                issue="Branch override references a missing branch.",
            )
        if branch.tenant_id != tenant_id:
            raise GLMappingError(
                tenant_id=tenant_id,
                concept_code=concept_code,
                branch_id=branch_id,
                issue="Branch override belongs to a different tenant.",
            )

    account = _get_related(GLAccount, mapping.gl_account_id)
    if account is None:
        raise GLMappingError(
            tenant_id=tenant_id,
            concept_code=concept_code,
            branch_id=branch_id,
            issue="Mapped GL account does not exist.",
        )
    if account.tenant_id != tenant_id:
        raise GLMappingError(
            tenant_id=tenant_id,
            concept_code=concept_code,
            branch_id=branch_id,
            issue="Mapped GL account belongs to a different tenant.",
        )
    if not account.is_active:
        raise GLMappingError(
            tenant_id=tenant_id,
            concept_code=concept_code,
            branch_id=branch_id,
            issue="Mapped GL account is inactive.",
        )
    if account.is_header:
        raise GLMappingError(
            tenant_id=tenant_id,
            concept_code=concept_code,
            branch_id=branch_id,
            issue="Mapped GL account is a header/group account and is not postable.",
        )
    return account


# ─────────────────────────────────────────────────────────────────────────────
# Connection-based resolution (safe inside a mapper flush)
# ─────────────────────────────────────────────────────────────────────────────

# CASH/BANK are liquidity-owned concepts (see GL_CONCEPT_REGISTRY): they have
# no GLAccountMapping rows on purpose. The configuration the branch flush needs
# is the tenant's chart itself — the root cash/bank account a branch drawer is
# derived from. Read it with raw SQL on the mapper-event connection: an ORM
# query (or a lazy relationship) inside the flush cannot see chart rows that
# were written earlier in the same transaction.
_LIQUIDITY_KIND_BY_CONCEPT = {GL_CONCEPT_CASH: "cash", GL_CONCEPT_BANK: "bank"}
_LIQUIDITY_ROOT_NAMES = {
    "cash": "Cash and Cash Equivalents",
    "bank": "Bank Accounts",
}


def _liquidity_kind_for_concept(tenant_id: int, concept_code: str, branch_id: int | None) -> str:
    normalized = _normalize_concept_code(
        tenant_id=tenant_id,
        concept_code=concept_code,
        branch_id=branch_id,
    )
    kind = _LIQUIDITY_KIND_BY_CONCEPT.get(normalized)
    if kind is None:
        raise GLMappingError(
            tenant_id=tenant_id,
            concept_code=normalized,
            branch_id=branch_id,
            issue="Concept is not liquidity-owned; an explicit account code is required.",
        )
    return kind


def resolve_account_code_on_connection(
    connection,
    tenant_id: int,
    concept_code: str,
    branch_id: int | None = None,
) -> str:
    """Resolve a liquidity concept to its configured chart code using the connection.

    Unlike :func:`resolve_gl_account` this never touches ``db.session`` and
    never lazy-loads an ORM relationship, so it is safe inside a flush. Reading
    through the connection also sees chart rows written earlier in the same
    transaction — the exact case an ORM query during a flush misses.

    Fail-closed: a disabled flag, a non-liquidity concept, or a tenant with no
    configured cash/bank chart account raises :class:`GLMappingError`. There is
    deliberately no hardcoded account-code fallback.
    """
    if not is_dynamic_gl_mapping_enabled():
        raise GLMappingError(
            tenant_id=tenant_id,
            concept_code=concept_code,
            branch_id=branch_id,
            issue="ENABLE_DYNAMIC_GL_MAPPING is disabled; refusing to guess an account code.",
        )

    kind = _liquidity_kind_for_concept(tenant_id, concept_code, branch_id)

    # 1. A configured liquidity drawer already in the chart: its parent code is
    #    the root every branch drawer of this kind is derived from.
    parent_rows = connection.execute(
        text(
            "SELECT p.code FROM gl_accounts a "
            "JOIN gl_accounts p ON p.id = a.parent_id "
            "WHERE a.tenant_id = :tenant_id AND a.liquidity_kind = :kind "
            "AND a.is_active = TRUE AND a.is_header = FALSE "
            "AND p.tenant_id = :tenant_id AND p.is_active = TRUE "
            "ORDER BY a.is_default_liquidity DESC, a.id ASC"
        ),
        {"tenant_id": tenant_id, "kind": kind},
    ).fetchall()
    for row in parent_rows:
        if row[0]:
            return cast(str, row[0])

    # 2. First branch of a provisioned tenant: resolve the configured root
    #    account by its chart name (BASE_ACCOUNTS), not by a hardcoded code.
    root = connection.execute(
        text(
            "SELECT code FROM gl_accounts "
            "WHERE tenant_id = :tenant_id AND name = :name AND is_active = TRUE "
            "ORDER BY id ASC LIMIT 1"
        ),
        {"tenant_id": tenant_id, "name": _LIQUIDITY_ROOT_NAMES[kind]},
    ).fetchone()
    if root is not None:
        return cast(str, root[0])

    raise GLMappingError(
        tenant_id=tenant_id,
        concept_code=concept_code,
        branch_id=branch_id,
        issue=f"No configured {kind} liquidity chart account exists for this tenant.",
    )
