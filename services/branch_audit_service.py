import logging

from sqlalchemy import text

from models._constants import GL_CONCEPT_BANK, GL_CONCEPT_CASH
from services.gl_account_resolver import GLMappingError, resolve_account_code_on_connection

logger = logging.getLogger(__name__)


def _branch_liquidity_account_code(parent_code, branch_id):
    return f"{parent_code}-B{int(branch_id)}"


def ensure_branch_liquidity_account(connection, branch, parent_code, liquidity_kind, name_prefix, name_prefix_ar):
    parent = connection.execute(
        text("SELECT id FROM gl_accounts WHERE tenant_id = :tenant_id AND code = :code LIMIT 1"),
        {"tenant_id": branch.tenant_id, "code": parent_code},
    ).fetchone()
    if not parent:
        logger.debug(
            "Skipped %s liquidity account for branch %s: parent %s is missing",
            liquidity_kind,
            branch.id,
            parent_code,
        )
        return
    code = _branch_liquidity_account_code(parent_code, branch.id)
    existing = connection.execute(
        text("SELECT id FROM gl_accounts WHERE tenant_id = :tenant_id AND code = :code LIMIT 1"),
        {"tenant_id": branch.tenant_id, "code": code},
    ).fetchone()
    from utils.currency_utils import resolve_tenant_base_currency

    params = {
        "tenant_id": branch.tenant_id,
        "code": code,
        "name": f"{name_prefix} - {branch.name}",
        "name_ar": f"{name_prefix_ar} {branch.name}",
        "parent_id": parent[0],
        "branch_id": branch.id,
        "liquidity_kind": liquidity_kind,
        "currency": resolve_tenant_base_currency(tenant_id=branch.tenant_id),
    }
    if existing:
        connection.execute(
            text("""
                UPDATE gl_accounts SET name = :name, name_ar = :name_ar, parent_id = :parent_id,
                branch_id = :branch_id, type = 'asset', currency = :currency, is_active = TRUE,
                is_header = FALSE, level = 3, liquidity_kind = :liquidity_kind,
                is_default_liquidity = TRUE, updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
            """),
            {**params, "id": existing[0]},
        )
        return
    connection.execute(
        text("""
            INSERT INTO gl_accounts (tenant_id, code, name, name_ar, parent_id, branch_id,
                type, currency, is_active, is_header, level, liquidity_kind, is_default_liquidity,
                is_reconcile, created_at, updated_at)
            VALUES (:tenant_id, :code, :name, :name_ar, :parent_id, :branch_id,
                'asset', :currency, TRUE, FALSE, 3, :liquidity_kind, TRUE,
                FALSE, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """),
        params,
    )


def _tenant_has_gl_chart(connection, tenant_id) -> bool:
    """Read-only, tenant-scoped probe on the flush connection.

    A tenant that has not been provisioned yet (no chart rows at all) has no
    configured cash/bank account to derive branch drawers from. There is
    deliberately no hardcoded account code to fall back to; provisioning the
    chart later creates the drawers for every active branch.
    """
    row = connection.execute(
        text("SELECT 1 FROM gl_accounts WHERE tenant_id = :tenant_id LIMIT 1"),
        {"tenant_id": tenant_id},
    ).fetchone()
    return row is not None


def register_branch_event_listeners():
    from sqlalchemy import event

    from models import Branch

    @event.listens_for(Branch, "after_insert")
    @event.listens_for(Branch, "after_update")
    def _handler(mapper, connection, target):
        if not target.id or not target.tenant_id or not target.is_active:
            return
        if not _tenant_has_gl_chart(connection, target.tenant_id):
            logger.debug(
                "Skipped liquidity accounts for branch %s: tenant %s has no GL chart yet",
                target.id,
                target.tenant_id,
            )
            return
        try:
            # Resolve through the mapper-event connection, never through
            # db.session: ORM queries and lazy relationships cannot see chart
            # rows written earlier in this flush, which made the old code fall
            # back to hardcoded account codes. Raw SQL on the connection sees
            # the whole transaction and a missing configuration is now fatal.
            cash_account = resolve_account_code_on_connection(
                connection,
                target.tenant_id,
                GL_CONCEPT_CASH,
                branch_id=target.id,
            )
            bank_account = resolve_account_code_on_connection(
                connection,
                target.tenant_id,
                GL_CONCEPT_BANK,
                branch_id=target.id,
            )
            ensure_branch_liquidity_account(
                connection,
                target,
                cash_account,
                "cash",
                "صندوق",
                "صندوق",
            )
            ensure_branch_liquidity_account(connection, target, bank_account, "bank", "بنك", "بنك")
        except GLMappingError as e:
            logger.error("فشل resolving حساب السيولة للفرع %s: %s", target.id, e)
            raise
        except Exception as e:
            logger.error("Failed to ensure financial accounts for branch %s: %s", target.id, e)
            raise
