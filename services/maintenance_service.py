# ARCH-LATE-IMPORT (allowlist): maintenance/owner ops run from CLI and HTTP.
# create_app() is the only way to obtain an app context when no request exists;
# current_app is already preferred where possible. Tests patch this fallback.
"""
Maintenance services for AZADEXA ERP.

Provides internal API endpoints for the Owner Dashboard database maintenance tools.
"""

import os

from sqlalchemy import create_engine, text


def _maintenance_engine(*, autocommit: bool = False):
    """A short-lived engine for out-of-band maintenance DDL, disposed on exit.

    These operations - drop an index, delete orphaned rows, patch the default
    tenant, drop stale test databases - run outside the request session because
    they issue DDL or target a different database, so they cannot borrow
    db.engine.

    Each of them used to call create_engine() inline and never dispose it.
    ``engine.begin()`` closes the *connection*; the *pool* survives. So every
    call left a live pool behind, and four functions invoked repeatedly
    accumulate until PostgreSQL refuses new connections - at which point the
    failure lands in whatever ran next rather than where it started. That is
    the signature of an order-dependent failure, and it is why
    test_maintenance_service.py passed alone and failed in a large selection.

    Used as ``with _maintenance_engine() as engine:`` so disposal also happens on
    the exception path.

    autocommit=True additionally strips the psycopg2 driver prefix and sets
    AUTOCOMMIT isolation. Only DROP DATABASE needs that - it cannot run inside a
    transaction block - so only the dropdatabases path asks for it.

    create_engine is resolved at module scope, not imported inside the function,
    so that ``mocker.patch.object(maintenance_service, "create_engine")``
    actually intercepts it. A function-local import cannot be patched that way,
    which would leave cleanup_test_databases running its real
    ``DROP DATABASE`` against whatever DATABASE_URL the environment carries -
    during a test run that is the test database itself.
    """
    from contextlib import contextmanager

    @contextmanager
    def _cm():
        url = os.environ.get(
            "DATABASE_URL",
            "postgresql+psycopg2://postgres:123@localhost:5432/azad_uae",
        )
        kwargs = {}
        if autocommit:
            url = url.replace("postgresql+psycopg2", "postgresql")
            kwargs["isolation_level"] = "AUTOCOMMIT"
        engine = create_engine(url, **kwargs)
        try:
            yield engine
        finally:
            engine.dispose()

    return _cm()


class MaintenanceService:
    """Database maintenance operations for owner dashboard."""

    @staticmethod
    def fix_cost_centers_index() -> dict:
        """
        Drop old unique index on code and clean up NULL tenant_id cost centers.

        This operation:
        1. Drops the deprecated 'ix_cost_centers_code' index if it exists
        2. Deletes orphaned cost centers that still have NULL tenant_id (legacy data)

        Returns:
            dict: Result with keys 'dropped_index' (bool), 'deleted_rows' (int)
        """
        with _maintenance_engine() as engine:
            result: dict = {"dropped_index": False, "deleted_rows": 0, "index_error": None}
            with engine.begin() as conn:
                exists = conn.execute(
                    text("SELECT 1 FROM pg_indexes WHERE indexname = 'ix_cost_centers_code' LIMIT 1")
                ).scalar()
                if exists:
                    # The application role owns DML, not DDL. A refused DROP used
                    # to abort the transaction and made the DELETE below fail
                    # with InFailedSqlTransaction; the savepoint isolates it.
                    try:
                        with conn.begin_nested():
                            conn.execute(text("DROP INDEX ix_cost_centers_code"))
                        result["dropped_index"] = True
                    except Exception as e:
                        result["index_error"] = str(e)

                # Delete existing cost centers (they have NULL tenant_id)
                r = conn.execute(text("DELETE FROM cost_centers WHERE tenant_id IS NULL"))
                result["deleted_rows"] = r.rowcount
            return result

    @staticmethod
    def rebuild_gl_tree(cleanup_extra=False):
        """
        Rebuild GL accounts tree for all tenants.

        Args:
            cleanup_extra (bool): If True, deactivate extra accounts not in core tree

        Returns:
            dict: Rebuild report with statistics for all tenants
        """
        from app import create_app
        from models import Tenant
        from services.gl_tree_builder import GLTreeBuilder
        from utils.db_safety import atomic_transaction

        app = create_app()
        with app.app_context():
            # Get all active tenants
            tenants = Tenant.query.filter_by(is_active=True).all()
            print(f"Found {len(tenants)} active tenants")
            print("=" * 80)

            total_created = 0
            total_updated = 0
            total_converted = 0
            total_deactivated = 0
            tenants_updated = 0
            tenant_reports = []

            # One boundary for the whole rebuild. GLTreeBuilder.build() is now
            # flush-only: a CLI/direct call (no route above it) used to rely on
            # the deprecated commit= argument, so the tree was never persisted.
            # If any tenant fails, the exception escapes this block and the
            # whole rebuild rolls back — no half tree is committed. When an
            # HTTP route already owns a boundary, this becomes a SAVEPOINT and
            # the route keeps the single commit.
            from utils.tenanting import without_tenant_scope

            # Platform maintenance runs across every tenant while the actor is
            # the owner (often with no active tenant), so the write guard must
            # be told this is a deliberate cross-tenant operation.
            with atomic_transaction("rebuild_maintenance_gl_tree"), without_tenant_scope():
                for tenant in tenants:
                    print(f"\nProcessing Tenant: {tenant.name} (ID: {tenant.id}, Slug: {tenant.slug})")
                    print("-" * 80)

                    try:
                        # Build the GL tree (flush-only; the boundary above owns the commit)
                        audit_report = GLTreeBuilder.build(tenant.id, cleanup_extra=cleanup_extra)

                        # Print results
                        created_count = len(audit_report["created"])
                        updated_count = len(audit_report["updated"])
                        converted_count = len(audit_report["converted"])
                        deactivated_count = len(audit_report["deactivated"])
                        errors_count = len(audit_report["errors"])

                        if created_count or updated_count or converted_count or deactivated_count:
                            tenants_updated += 1

                        total_created += created_count
                        total_updated += updated_count
                        total_converted += converted_count
                        total_deactivated += deactivated_count

                        print(f"  Created: {created_count} accounts")
                        print(f"  Updated: {updated_count} accounts")
                        print(f"  Converted: {converted_count} accounts")
                        if cleanup_extra:
                            print(f"  Deactivated: {deactivated_count} extra accounts")

                        if errors_count:
                            print(f"  WARNING: {errors_count} errors!")
                            for err in audit_report["errors"]:
                                print(f"    - {err['code']}: {err['error']}")

                        # Validate the tree
                        validation = GLTreeBuilder.validate_tree(tenant.id)

                        if validation["valid"]:
                            print("  Validation: ✅ Tree is valid!")
                            print(f"  Total accounts: {validation['total_accounts']}")
                            print(f"  Core accounts present: {validation['core_accounts_found']}")
                            if validation["extra_accounts"]:
                                print(f"  Extra accounts found: {len(validation['extra_accounts'])}")
                        else:
                            print("  Validation: ❌ Tree has issues!")
                            for issue in validation["issues"]:
                                print(f"    - {issue['code']}: {issue['issue']}")

                            if validation["missing_core_accounts"]:
                                print(f"    - Missing {len(validation['missing_core_accounts'])} core accounts!")

                        tenant_reports.append(
                            {
                                "tenant_id": tenant.id,
                                "tenant_name": tenant.name,
                                "tenant_slug": tenant.slug,
                                "created": created_count,
                                "updated": updated_count,
                                "converted": converted_count,
                                "deactivated": deactivated_count,
                                "errors": errors_count,
                                "validation": validation,
                            }
                        )

                    except Exception as e:
                        print(f"  ERROR: Failed to process tenant {tenant.id}: {str(e)}")
                        import traceback

                        traceback.print_exc()
                        # Do not swallow: a contained failure would still be
                        # committed by the boundary above, leaving a half tree.
                        raise

            print("\n" + "=" * 80)
            print("✅ Rebuild Complete!")
            print("=" * 80)
            print(f"  Tenants updated: {tenants_updated}")
            print(f"  Total accounts created: {total_created}")
            print(f"  Total accounts updated: {total_updated}")
            print(f"  Total accounts converted: {total_converted}")
            if cleanup_extra:
                print(f"  Total accounts deactivated: {total_deactivated}")
            print("\nDone!")

            return {
                "tenants_updated": tenants_updated,
                "total_created": total_created,
                "total_updated": total_updated,
                "total_converted": total_converted,
                "total_deactivated": total_deactivated,
                "tenants": tenant_reports,
            }

    # Default Tenant Maintenance

    @staticmethod
    def _default_for_type(data_type: str):
        dt = (data_type or "").lower()
        if "boolean" in dt:
            return False
        if any(k in dt for k in ("int", "numeric", "decimal", "money", "real", "double", "float")):
            return 0
        if "json" in dt:
            return "{}"
        if any(k in dt for k in ("timestamp", "date", "time")):
            return "now()"
        if "uuid" in dt:
            import uuid

            return str(uuid.uuid4())
        return ""














def fix_cost_centers_index_api():
    """API endpoint for owner dashboard to fix cost centers index."""
    return MaintenanceService.fix_cost_centers_index()


def rebuild_gl_tree_api(cleanup_extra=False):
    """API endpoint for owner dashboard to rebuild GL account tree."""
    return MaintenanceService.rebuild_gl_tree(cleanup_extra=cleanup_extra)














