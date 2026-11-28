"""Database tools, SQL console, and maintenance routes for the owner blueprint."""

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from flask_babel import gettext

from services.logging_core import LoggingCore
from services.owner_ops_service import OwnerOpsService
from utils.db_safety import atomic_transaction
from utils.error_messages import safe_error
from utils.safe_sql import (
    count_query,
    delete_all_query,
    insert_query,
    select_all_query,
    update_row_query,
)

from .common import (
    Tenant,
    User,
    current_app,
    current_user,
    db,
    error_response,
    flash,
    inspect,
    owner_bp,
    owner_required,
    redirect,
    render_template,
    request,
    success_response,
    text,
    url_for,
)
from .shared import (
    _audit_owner_db_action,
    _inspector_column_names,
    _invalidate_owner_changes,
    _is_blocked_table,
    _is_sensitive_stats_table,
    _known_tables_map,
    _mask_db_uri,
    _resolve_browsable_table,
    _resolve_known_table,
    _resolve_truncatable_table,
    _validate_postgresql_uri,
    _validate_select_only_sql,
)

logger = logging.getLogger(__name__)

_EXPORT_FORMATS = frozenset({"sql", "json"})


@owner_bp.route("/database-tools")
@owner_required
def database_tools():
    from sqlalchemy import inspect

    inspector = inspect(db.engine)
    tables_info = []
    restricted_count = 0

    for table_name in inspector.get_table_names():
        safe_table = _resolve_known_table(table_name)
        if not safe_table:
            continue
        if _is_sensitive_stats_table(safe_table):
            restricted_count += 1
            continue

        columns = inspector.get_columns(safe_table)
        indexes = inspector.get_indexes(safe_table)
        row_count = db.session.execute(count_query(db.engine, safe_table)).scalar()

        tables_info.append(
            {
                "name": safe_table,
                "columns_count": len(columns),
                "indexes_count": len(indexes),
                "rows_count": row_count,
            }
        )

    _audit_owner_db_action(
        "view_database_tools",
        {
            "visible_tables": len(tables_info),
            "restricted_tables": restricted_count,
        },
    )

    return render_template(
        "owner/database_tools.html",
        tables=tables_info,
        restricted_tables=restricted_count,
    )


@owner_bp.route("/execute-query", methods=["POST"])
@owner_required
def execute_query():
    from sqlalchemy import text

    query_text = request.form.get("query", "").strip()

    if not query_text:
        return error_response(message="Query is empty", status_code=400)

    ok, validation_error = _validate_select_only_sql(query_text)
    if not ok:
        current_app.logger.warning(
            "execute_query rejected user_id=%s reason=%s",
            current_user.id,
            validation_error,
        )
        return error_response(message=validation_error or "Invalid SQL query", status_code=400)

    try:
        result = db.session.execute(text(query_text))

        rows = result.fetchall()
        columns = result.keys()

        data = [dict(zip(columns, row, strict=False)) for row in rows]

        _audit_owner_db_action("execute_query", {"query_prefix": query_text[:200], "row_count": len(data)})

        return success_response(data={"rows": data, "count": len(data)})

    except Exception:
        current_app.logger.exception("Owner database query failed")
        return error_response(message=gettext("تعذر تنفيذ الاستعلام حالياً"), status_code=400)


@owner_bp.route("/clear-cache", methods=["POST"])
@owner_required
def clear_cache():
    from extensions import cache

    try:
        cache.clear()
        flash(gettext("✅ تم مسح الذاكرة المؤقتة بنجاح"), "success")
    except Exception as e:
        LoggingCore.log_error(
            message=f"Cache clear failed: {e}",
            category="BACKEND",
            level="WARNING",
            source="routes.owner.clear_cache",
            exception=e,
        )
        # If Redis is down, gracefully degrade to null cache temporarily
        try:
            cache_type = getattr(cache, "cache", None)
            type_name = type(cache_type).__name__ if cache_type else "unknown"
            if type_name != "NullCache":
                app = cache.app if hasattr(cache, "app") else None
                if app:
                    cache.init_app(app, config={"CACHE_TYPE": "null"})
            flash(
                gettext("⚠️ Redis غير متاح — تم التبديل لـ null cache وتجاوز الخطأ"),
                "warning",
            )
        except Exception as inner:
            LoggingCore.log_error(
                message=f"Cache fallback to null also failed: {inner}",
                category="BACKEND",
                level="ERROR",
                source="routes.owner.clear_cache.fallback",
                exception=inner,
            )
            flash(gettext(f"❌ خطأ: {safe_error(e, context=__name__)}"), "danger")

    return redirect(url_for("owner.dashboard"))


@owner_bp.route("/truncate-table", methods=["POST"])
@owner_required
def truncate_table():
    """مسح جدول بالكامل"""
    table_name = request.form.get("table_name")
    confirm = request.form.get("confirm")

    if confirm != "YES_DELETE_ALL":
        flash(gettext("❌ يجب كتابة YES_DELETE_ALL للتأكيد"), "danger")
        return redirect(url_for("owner.database_tools"))

    safe_table = _resolve_truncatable_table(str(table_name or ""))
    if not safe_table:
        current_app.logger.warning(
            "truncate_table rejected table=%r user_id=%s",
            table_name,
            current_user.id,
        )
        flash(gettext("❌ جدول غير معروف أو محمي — لا يمكن مسحه"), "danger")
        return redirect(url_for("owner.database_tools"))

    try:
        with atomic_transaction("truncate_table"):
            db.session.execute(delete_all_query(db.engine, safe_table))

        LoggingCore.log_audit(
            "truncate_table",
            "database",
            0,
            {"table": safe_table, "requested_name": table_name},
        )

        flash(gettext(f"✅ تم مسح جدول {safe_table} بنجاح"), "success")
    except Exception as e:
        flash(gettext(f"❌ خطأ: {safe_error(e, context=__name__)}"), "danger")

    return redirect(url_for("owner.database_tools"))


@owner_bp.route("/browse-table/<table_name>")
@owner_required
def browse_table(table_name):
    """تصفح محتويات جدول"""
    page = request.args.get("page", 1, type=int)
    per_page = 50

    safe_table = _resolve_browsable_table(table_name)
    if not safe_table:
        flash(gettext("❌ جدول غير معروف أو غير مسموح"), "danger")
        return redirect(url_for("owner.database_tools"))

    try:
        count_result = db.session.execute(count_query(db.engine, safe_table))
        total = count_result.scalar() or 0

        offset = (page - 1) * per_page
        result = db.session.execute(select_all_query(db.engine, safe_table, limit=per_page, offset=offset))

        rows = result.fetchall()
        columns = result.keys()

        total_pages = (total + per_page - 1) // per_page

        return render_template(
            "owner/browse_table.html",
            table_name=safe_table,
            columns=columns,
            rows=rows,
            page=page,
            total_pages=total_pages,
            total=total,
        )

    except Exception as e:
        flash(gettext(f"❌ خطأ: {safe_error(e, context=__name__)}"), "danger")
        return redirect(url_for("owner.database_tools"))


@owner_bp.route("/update-row/<table_name>/<int:row_id>", methods=["POST"])
@owner_required
def update_row(table_name, row_id):
    """تحديث صف في جدول — للتعديل المرئي من أدوات قاعدة البيانات."""
    safe_table = _resolve_browsable_table(table_name)
    if not safe_table:
        return error_response(message=gettext("جدول غير مسموح"), status_code=403)

    updates = request.get_json(silent=True) or {}
    if not updates:
        return error_response(message=gettext("لا توجد بيانات للتحديث"), status_code=400)

    try:
        inspector = inspect(db.engine)
        columns = {col["name"] for col in inspector.get_columns(safe_table)}
        pk_cols = inspector.get_pk_constraint(safe_table).get("constrained_columns") or []
        if not pk_cols:
            return error_response(message=gettext("الجدول بدون مفتاح أساسي"), status_code=400)
        pk_name = pk_cols[0]

        safe_updates = {}
        for col, val in updates.items():
            if col not in columns or col == pk_name:
                continue
            safe_updates[col] = val if val != "" else None

        if not safe_updates:
            return error_response(message=gettext("لا حقول صالحة للتحديث"), status_code=400)

        with atomic_transaction("update_table_row"):
            db.session.execute(update_row_query(db.engine, safe_table, pk_name, row_id, safe_updates))

        LoggingCore.log_audit(
            "update_row",
            "database",
            row_id,
            {"table": safe_table, "columns": list(safe_updates.keys())},
        )
        return success_response()
    except Exception:
        current_app.logger.exception("Owner table row update failed")
        return error_response(message=gettext("تعذر تحديث السجل حالياً"), status_code=500)


@owner_bp.route("/edit-table-data/<table_name>")
@owner_required
def edit_table_data(table_name):
    """تعديل بيانات الجدول"""
    safe_table = _resolve_browsable_table(table_name)
    if not safe_table:
        flash(gettext("❌ جدول غير معروف أو غير مسموح"), "danger")
        return redirect(url_for("owner.database_tools"))

    try:
        result = db.session.execute(select_all_query(db.engine, safe_table, limit=100))
        rows = result.fetchall()
        columns = result.keys()

        return render_template("owner/edit_table.html", table_name=safe_table, columns=columns, rows=rows)

    except Exception as e:
        flash(gettext(f"❌ خطأ: {safe_error(e, context=__name__)}"), "danger")
        return redirect(url_for("owner.database_tools"))


@owner_bp.route("/sql-console", methods=["GET", "POST"])
@owner_required
def sql_console():
    """SQL Console - تنفيذ استعلامات مباشرة"""
    result_data = None
    error = None

    if request.method == "POST":
        sql_query = request.form.get("sql_query", "").strip()
        ok, validation_error = _validate_select_only_sql(sql_query)
        if not ok:
            error = validation_error
        else:
            try:
                result = db.session.execute(text(sql_query))
                rows = result.fetchall()
                columns = result.keys()
                result_data = {
                    "columns": list(columns),
                    "rows": [list(row) for row in rows],
                    "count": len(rows),
                }

                LoggingCore.log_audit(
                    "sql_execute",
                    "database",
                    0,
                    {"query": sql_query[:200]},
                )

            except Exception as e:
                from utils.helpers import sanitize_error_message

                error = sanitize_error_message(e)

    return render_template("owner/sql_console.html", result=result_data, error=error)


@owner_bp.route("/export-database", methods=["POST"])
@owner_required
def export_database():
    """تصدير قاعدة البيانات"""
    export_format = (request.form.get("format") or "sql").strip().lower()

    if export_format not in _EXPORT_FORMATS:
        flash(gettext("❌ صيغة تصدير غير مدعومة"), "danger")
        return redirect(url_for("owner.database_tools"))

    try:
        backup_dir = "instance/backups/exports"
        os.makedirs(backup_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        if export_format == "sql":
            filename = f"db_export_{timestamp}.sql"
            filepath = os.path.join(backup_dir, filename)
            from services.backup_exec import run_pg_tool
            from services.backup_service import BackupService

            params = BackupService._parse_db_url()
            pg_dump = BackupService._resolve_pg_tool("pg_dump", "PG_DUMP_PATH")
            if not params or not pg_dump:
                flash(gettext("pg_dump غير متوفر"), "danger")
                return redirect(url_for("owner.list_backups"))
            env = os.environ.copy()
            if params.get("password"):
                env["PGPASSWORD"] = params["password"]
            cmd = [
                pg_dump,
                "--host",
                params["host"],
                "--port",
                params["port"],
                "--username",
                params["username"],
                "--file",
                filepath,
                params["dbname"],
            ]
            proc = run_pg_tool(cmd, env=env, timeout=3600)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout or "pg_dump failed")[:200])

            flash(gettext(f"✅ تم التصدير: {filename}"), "success")
            _audit_owner_db_action("export_database", {"format": "sql", "filename": filename})

        elif export_format == "json":  # pragma: no cover - validated above, unreachable else
            filename = f"db_export_{timestamp}.json"
            filepath = os.path.join(backup_dir, filename)

            export_data = {}
            for table_name in _known_tables_map().values():
                if _is_blocked_table(table_name):
                    continue
                result = db.session.execute(select_all_query(db.engine, table_name))
                rows = result.fetchall()
                columns = result.keys()

                export_data[table_name] = [dict(zip(columns, row, strict=False)) for row in rows]

            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(export_data, f, ensure_ascii=False, indent=2, default=str)

            flash(gettext(f"✅ تم التصدير: {filename}"), "success")
            _audit_owner_db_action(
                "export_database",
                {"format": "json", "filename": filename, "tables": len(export_data)},
            )

    except Exception as e:
        current_app.logger.error("export_database failed user_id=%s: %s", current_user.id, e)
        flash(gettext(f"❌ خطأ في التصدير: {safe_error(e, context=__name__)}"), "danger")

    return redirect(url_for("owner.database_tools"))


@owner_bp.route("/convert-database", methods=["GET", "POST"])
@owner_required
def convert_database():
    """تحويل بين أنواع قواعد البيانات"""
    if request.method == "POST":
        target_db = (request.form.get("target_db") or "").strip()

        if not target_db:
            flash(gettext("⚠️ يرجى اختيار قاعدة البيانات المستهدفة."), "warning")
            return render_template("owner/convert_database.html")

        if target_db != "postgresql":
            flash(gettext("❌ هذا النظام يدعم PostgreSQL فقط."), "danger")
            return render_template("owner/convert_database.html")

        new_uri = (request.form.get("postgresql_uri") or "").strip()
        if not _validate_postgresql_uri(new_uri):
            flash(gettext("❌ رابط PostgreSQL غير صالح."), "danger")
            current_app.logger.warning(
                "convert_database rejected invalid URI user_id=%s",
                current_user.id,
            )
            return render_template("owner/convert_database.html")

        flash(gettext("🔄 جاري التحويل إلى PostgreSQL..."), "info")

        try:
            from sqlalchemy import create_engine

            target_engine = create_engine(new_uri)

            tables_copied = 0
            rows_copied = 0

            with target_engine.begin() as conn:
                for table_name in _known_tables_map().values():
                    if _is_blocked_table(table_name):
                        continue

                    allowed_columns = _inspector_column_names(table_name)
                    if not allowed_columns:
                        continue

                    result = db.session.execute(select_all_query(db.engine, table_name))
                    rows = result.fetchall()
                    if not rows:
                        continue

                    row_keys = list(result.keys())
                    row_columns = [c for c in row_keys if c in allowed_columns]
                    if not row_columns:
                        continue

                    for row in rows:
                        row_dict: dict[str, Any] = dict(zip(result.keys(), row, strict=False))
                        payload = {col: row_dict[col] for col in row_columns}
                        conn.execute(insert_query(db.engine, table_name, payload))
                        rows_copied += 1

                    tables_copied += 1

            flash(gettext("✅ تم التحويل إلى PostgreSQL بنجاح!"), "success")
            _audit_owner_db_action(
                "convert_database",
                {
                    "target": _mask_db_uri(new_uri),
                    "tables_copied": tables_copied,
                    "rows_copied": rows_copied,
                },
            )

        except Exception as e:
            current_app.logger.error(
                "convert_database failed user_id=%s target=%s: %s",
                current_user.id,
                _mask_db_uri(new_uri),
                e,
            )
            flash(gettext(f"❌ خطأ في التحويل: {safe_error(e, context=__name__)}"), "danger")

    return render_template("owner/convert_database.html")


@owner_bp.route("/database-optimize", methods=["POST"])
@owner_required
def database_optimize():
    try:
        from utils.database_optimizer import DatabaseOptimizer

        vacuum_result = DatabaseOptimizer.vacuum_postgres()
        analyze_result = DatabaseOptimizer.analyze_tables()
        if vacuum_result.get("success") and analyze_result.get("success"):
            flash(gettext("✅ تم تحسين قاعدة البيانات وتحليل الجداول بنجاح"), "success")
        else:
            msg = vacuum_result.get("error") or analyze_result.get("error") or gettext("عملية التحسين لم تكتمل")
            flash(gettext(f"⚠️ تحذير: {msg}"), "warning")
    except Exception as e:
        flash(gettext(f"❌ خطأ في التحسين: {safe_error(e, context=__name__)}"), "danger")

    return redirect(url_for("owner.system_health"))


@owner_bp.route("/verify-backups")
@owner_required
def verify_backups():
    try:
        from services.backup_service import BackupService

        backups = BackupService.list_backups()

        verified = []
        for backup in backups:
            fn = backup.get("filename", "")
            result = BackupService.verify_backup(fn) if fn else {"valid": False}
            verified.append(
                {
                    "filename": fn or "Unknown",
                    "size": backup.get("size_mb", 0),
                    "created": backup.get("datetime", backup.get("timestamp", "Unknown")),
                    "valid": bool(result.get("valid")),
                    "format": result.get("format"),
                    "errors": result.get("errors", []),
                }
            )

        return render_template("owner/verify_backups.html", backups=verified)

    except Exception as e:
        flash(gettext(f"خطأ في تحميل النسخ الاحتياطية: {safe_error(e, context=__name__)}"), "danger")
        return redirect(url_for("owner.dashboard"))


@owner_bp.route("/data-cleanup", methods=["GET", "POST"])
@owner_required
def data_cleanup():
    if request.method == "POST":
        # A tiny or absurd "days" value must not turn a cleanup into a wipe.
        days = min(max(request.form.get("days", 90, type=int) or 90, 1), 3650)
        cleanup_type = (request.form.get("cleanup_type") or "").strip()
        confirmation = (request.form.get("confirm_cleanup") or "").strip()

        if not cleanup_type or cleanup_type not in ("logs", "archived"):
            flash(gettext("⚠️ يرجى اختيار نوع البيانات للحذف."), "warning")
            stats = OwnerOpsService.data_cleanup_stats()
            return render_template("owner/data_cleanup.html", stats=stats)

        if confirmation != "DELETE OLD DATA":
            flash(gettext("⚠️ يلزم كتابة DELETE OLD DATA لتأكيد الحذف."), "warning")
            stats = OwnerOpsService.data_cleanup_stats()
            return render_template("owner/data_cleanup.html", stats=stats)

        cutoff_date = datetime.now(UTC) - timedelta(days=days)
        deleted_count = 0

        try:
            with atomic_transaction("data_cleanup"):
                if cleanup_type == "logs":
                    deleted_count = OwnerOpsService.delete_old_audit_logs(
                        cutoff_date, actor_id=current_user.id, reason="owner data_cleanup"
                    )
                else:
                    deleted_count = OwnerOpsService.delete_old_archived_records(
                        cutoff_date, actor_id=current_user.id, reason="owner data_cleanup"
                    )
            LoggingCore.log_audit(
                action="delete",
                table_name=f"data_cleanup_{cleanup_type}",
                record_id=None,
                changes={"days": days, "cutoff": cutoff_date.isoformat(), "deleted": deleted_count},
                severity="high",
            )
        except Exception as e:
            flash(gettext(f"❌ خطأ في التنظيف: {safe_error(e, context=__name__)}"), "danger")
            return redirect(url_for("owner.data_cleanup"))
        _invalidate_owner_changes()
        flash(gettext(f"✅ تم حذف {deleted_count} سجل قديم"), "success")
        return redirect(url_for("owner.data_cleanup"))

    stats = OwnerOpsService.data_cleanup_stats()

    return render_template("owner/data_cleanup.html", stats=stats)


@owner_bp.route("/import-export-tools")
@owner_required
def import_export_tools():
    return render_template("owner/import_export_tools.html")


@owner_bp.route("/export-excel/<table_name>")
@owner_required
def export_excel(table_name):
    normalized = (table_name or "").strip().lower()

    # Platform-owned exports only. Tenant business tables stay blocked to
    # preserve tenant isolation; those exports belong in the tenant's panel.
    columns = {
        "tenants": ("id", "name", "slug", "country", "is_active", "default_currency", "created_at"),
        "users": ("id", "username", "email", "tenant_id", "is_active", "is_owner", "created_at"),
    }
    if normalized not in columns:
        if _is_blocked_table(normalized) or _is_blocked_table(table_name):
            current_app.logger.warning(
                "export_excel rejected entity=%r user_id=%s (tenant business table)",
                table_name,
                current_user.id,
            )
            flash(gettext("❌ تصدير جداول بيانات المستأجرين محظور من لوحة المالك"), "danger")
        else:
            flash(gettext("❌ جدول غير موجود"), "danger")
        return redirect(url_for("owner.import_export_tools"))

    import csv
    import io

    from flask import Response

    from utils.tenanting import without_tenant_scope

    model = Tenant if normalized == "tenants" else User
    fields = columns[normalized]
    with without_tenant_scope():
        rows = db.session.query(model).order_by(model.id).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(fields)
    for row in rows:
        writer.writerow([getattr(row, f, "") for f in fields])
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{normalized}.csv"'},
    )


@owner_bp.route("/api/recent-audit-logs")
@owner_required
def api_recent_audit_logs():
    """API endpoint for maintenance audit log display."""
    logs = OwnerOpsService.recent_maintenance_audit_logs()

    return success_response(
        data={
            "logs": [
                {
                    "timestamp": log.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                    "action": log.action,
                    "success": (log.metadata.get("success", True) if log.metadata else True),
                    "details": log.details or "",
                }
                for log in logs
            ]
        }
    )
