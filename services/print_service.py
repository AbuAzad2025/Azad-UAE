"""
Print Service — Professional Printing Engine
محرك الطباعة الاحترافي مع دعم PDF، طباعة جماعية، سجل طباعة
"""

import logging
from typing import Any

from flask import current_app
from flask_login import current_user

logger = logging.getLogger(__name__)


class PrintService:
    """Professional print service with PDF generation, bulk print, and audit logging."""

    # Valid template names for invoices and receipts
    INVOICE_TEMPLATES = {"modern", "classic", "gulf", "minimal", "simple"}
    RECEIPT_TEMPLATES = {"modern", "classic", "gulf", "minimal", "simple", "payment_voucher"}

    # Per-document metadata used to derive the deterministic QR fallback
    # payload. The keys mirror the document objects passed by the routes, so
    # the generic print handler can build the same payload as a dedicated one.
    _RICH_DOC_META: dict[str, dict[str, str]] = {
        "sale": {"qr_type": "invoice", "number": "sale_number", "date": "sale_date", "user": "seller"},
        "receipt": {"qr_type": "receipt", "number": "receipt_number", "date": "receipt_date", "user": "user"},
        "payment": {"qr_type": "payment", "number": "payment_number", "date": "payment_date", "user": "user"},
        "purchase": {"qr_type": "purchase", "number": "purchase_number", "date": "purchase_date", "user": "user"},
        "expense": {"qr_type": "expense", "number": "expense_number", "date": "expense_date", "user": "user"},
        "cheque": {"qr_type": "cheque", "number": "cheque_number", "date": "cheque_date", "user": "user"},
    }

    PRINTABLE_DOCUMENTS: dict[str, dict[str, Any]] = {
        "purchase": {
            "template": "purchases/print.html",
            "model": "Purchase",
            "context_key": "purchase",
            "permission": "manage_purchases",
            "filename_attr": "purchase_number",
            "filename_prefix": "purchase",
        },
        "expense": {
            "template": "expenses/print.html",
            "model": "Expense",
            "context_key": "expense",
            "permission": "manage_expenses",
            "filename_attr": "expense_number",
            "filename_prefix": "expense",
        },
        "payroll_slip": {
            "template": "payroll/slip.html",
            "model": "PayrollTransaction",
            "context_key": "slip",
            "permission": "manage_payroll",
            "filename_attr": None,
            "filename_prefix": "salary_slip",
        },
        "cheque": {
            "template": "printing/cheque.html",
            "model": "Cheque",
            "context_key": "cheque",
            "permission": "manage_payments",
            "filename_attr": None,
            "filename_prefix": "cheque",
        },
        "packing_slip": {
            "template": "printing/packing_slip.html",
            "model": "Sale",
            "context_key": "sale",
            "permission": "manage_sales",
            "filename_attr": "sale_number",
            "filename_prefix": "packing_slip",
        },
        "sale": {
            "template": None,  # resolved dynamically via resolve_template()
            "model": "Sale",
            "context_key": "sale",
            "permission": "manage_sales",
            "filename_attr": "sale_number",
            "filename_prefix": "invoice",
        },
        "receipt": {
            "template": None,  # resolved dynamically via resolve_template()
            "model": "Receipt",
            "context_key": "receipt",
            "permission": "manage_payments",
            "filename_attr": "receipt_number",
            "filename_prefix": "receipt",
        },
        "payment": {
            "template": "receipts/payment_voucher.html",
            "model": "Payment",
            "context_key": "payment",
            "permission": "manage_payments",
            "filename_attr": "payment_number",
            "filename_prefix": "payment",
        },
        "customer_statement": {
            "template": "customers/statement_print.html",
            "model": "Customer",
            "context_key": "customer",
            "permission": "manage_customers",
            "filename_attr": None,
            "filename_prefix": "statement",
        },
        "supplier_statement": {
            "template": "suppliers/statement_print.html",
            "model": "Supplier",
            "context_key": "supplier",
            "permission": "manage_suppliers",
            "filename_attr": None,
            "filename_prefix": "statement",
        },
        "advanced_ledger": {
            "template": "ledger/professional_printing.html",
            "model": None,  # no model, custom query
            "context_key": "trial_balance_data",
            "permission": "view_ledger",
            "filename_attr": None,
            "filename_prefix": "trial_balance",
        },
    }

    @staticmethod
    def resolve_template(doc_type, tenant_id=None, requested_template=None):
        """Resolve the print template path for a document type.

        Args:
            doc_type: Document type key (sale, receipt, payment).
            tenant_id: Optional tenant ID to read the active template from the tenant profile.
            requested_template: Optional explicit template name from user query param.

        Returns:
            Template path string.
        """
        from services.invoice_profile_service import resolve_print_profile

        settings = resolve_print_profile(tenant_id) if tenant_id is not None else None
        active = settings.active_template if settings and settings.active_template else "modern"

        if doc_type == "sale":
            chosen = requested_template if requested_template in PrintService.INVOICE_TEMPLATES else active
            return f"invoices/{chosen}.html"

        if doc_type in ("receipt", "payment"):
            chosen = requested_template if requested_template in PrintService.RECEIPT_TEMPLATES else active
            return f"receipts/{chosen}.html"

        entry = PrintService.PRINTABLE_DOCUMENTS.get(doc_type)
        if entry and entry.get("template"):
            return entry["template"]

        logger.warning("No template resolved for doc_type=%s, falling back to invoices/modern.html", doc_type)
        return "invoices/modern.html"

    @staticmethod
    def _get_model(model_name):
        """Import and return a model class by name (lazy import to avoid circular deps)."""
        import models

        return getattr(models, model_name)

    @staticmethod
    def resolve_rich_print_context(
        tenant_id=None,
        *,
        document=None,
        document_type=None,
        doc_number=None,
        amount=None,
        currency=None,
        document_date=None,
        branch_id=None,
        settings=None,
        tenant=None,
        company=None,
        document_user_name=None,
        requested_template=None,
        extra_context=None,
    ):
        """Resolve the full, render-safe print context for any document.

        Every printable document needs the same extra facts — the amount in
        words, a verification QR, a UTC print timestamp, the print branch and
        the template picker. The generic print route only knows the document
        it was handed, so each fact is derived defensively and falls back to a
        render-safe empty value when a source is missing.

        Callers may pass already-resolved ``tenant``/``settings``/``company``
        to avoid a second profile read. ``extra_context`` is inspected for a
        known document key when ``document`` is omitted. Route-provided keys
        are applied by the callers *after* this helper, so they always win.
        """
        from datetime import UTC, datetime

        from utils.currency_utils import get_system_default_currency, resolve_default_currency
        from utils.number_to_arabic import number_to_arabic_words
        from utils.qr_generator import generate_qr_data_url

        extra_context = extra_context or {}

        # Reuse an already-resolved profile when possible; otherwise read it
        # once. Never let a profile failure break a document render.
        if settings is None or tenant is None or company is None:
            try:
                from services.invoice_profile_service import get_company_print_context

                p_tenant, p_settings, p_company = get_company_print_context(tenant_id=tenant_id)
                tenant = tenant if tenant is not None else p_tenant
                settings = settings if settings is not None else p_settings
                company = company if company is not None else p_company
            except Exception:
                logger.debug("Could not resolve print profile for rich context", exc_info=True)

        # Discover the document from the extra context when not passed.
        if document is None:
            for key in PrintService._RICH_DOC_META:
                candidate = extra_context.get(key)
                if candidate is not None and not isinstance(candidate, bool):
                    document = candidate
                    document_type = document_type or key
                    break

        doc_type = (document_type or "").lower()
        meta = PrintService._RICH_DOC_META.get(doc_type, {})
        is_sale = doc_type == "sale"
        template_set = PrintService.INVOICE_TEMPLATES if is_sale else PrintService.RECEIPT_TEMPLATES

        # Template picker.
        active_template = getattr(settings, "active_template", None) if settings else None
        current_template = requested_template or active_template or "modern"

        # Currency (used by both amount-in-words and the QR fallback payload).
        try:
            default_currency = resolve_default_currency(tenant)
        except Exception:
            default_currency = get_system_default_currency()
        if currency is None and document is not None:
            currency = getattr(document, "currency", None)

        # Amount in words.
        if amount is None and document is not None:
            amount = getattr(document, "total_amount", None)
            if amount is None:
                amount = getattr(document, "amount", None)
        try:
            amount_in_words = number_to_arabic_words(float(amount or 0), currency or default_currency)
        except Exception:
            logger.debug("Amount-in-words generation failed (non-blocking)", exc_info=True)
            amount_in_words = ""

        # Print branch (tenant-scoped).
        if branch_id is None and document is not None:
            branch_id = getattr(document, "branch_id", None)
        print_branch = None
        if branch_id:
            try:
                from models import Branch

                print_branch = Branch.query.filter_by(id=branch_id, tenant_id=tenant_id).first()
            except Exception:
                logger.debug("Print branch lookup failed (non-blocking)", exc_info=True)

        # Document user (seller / receipt.user) — kept separate from the
        # logged-in user used for the "printed by" audit line.
        if document_user_name is None and document is not None:
            user = getattr(document, meta.get("user", "user"), None) if meta else None
            if user is None:
                user = getattr(document, "seller", None) or getattr(document, "user", None)
            if user is not None:
                if hasattr(user, "get_display_name"):
                    document_user_name = user.get_display_name("ar")
                else:
                    document_user_name = getattr(user, "full_name", None) or getattr(user, "username", None) or ""
        document_user_name = document_user_name or ""

        # Verification QR — same deterministic fallback payload as the
        # dedicated sale/receipt routes when no verification row exists.
        qr_data_url = ""
        if settings is not None and getattr(settings, "enable_qr_code", False) and document is not None:
            number_attr = meta.get("number", "")
            date_attr = meta.get("date", "")
            raw_date = getattr(document, date_attr, None) if date_attr else None
            try:
                date_str = (
                    raw_date.strftime("%Y-%m-%d") if raw_date is not None and hasattr(raw_date, "strftime") else ""
                )
            except Exception:
                date_str = ""

            company_name_ar = getattr(settings, "company_name_ar", None) if settings else None
            if not company_name_ar or company_name_ar == "None":
                company_name_ar = (
                    company.get("name_ar") if isinstance(company, dict) else getattr(company, "name_ar", None)
                )
            if not company_name_ar:
                company_name_ar = getattr(tenant, "name_ar", None) or ""

            doc_number = doc_number or (getattr(document, number_attr, None) if number_attr else None) or ""
            fallback_payload = {
                "t": meta.get("qr_type", doc_type or "invoice"),
                "n": doc_number,
                "a": float(amount or 0),
                "c": currency or default_currency,
                "d": date_str,
                "co": company_name_ar,
                "u": document_user_name,
                "b": print_branch.name if print_branch else "",
            }
            try:
                from services.document_verification_service import DocumentVerificationService

                verification_type = "sale" if is_sale else doc_type
                ver = DocumentVerificationService.get_or_create_verification(verification_type, document.id, tenant_id)
                if ver is not None and getattr(ver, "public_token", None):
                    from flask import url_for

                    verify_url = url_for("public.verify_document", token=ver.public_token, _external=True)
                    qr_data_url = generate_qr_data_url(verify_url)
                else:
                    qr_data_url = generate_qr_data_url(fallback_payload)
            except Exception:
                logger.debug("Verification QR generation failed (non-blocking)", exc_info=True)
                qr_data_url = ""

        return {
            "amount_in_words": amount_in_words,
            "qr_data_url": qr_data_url,
            "printed_at": datetime.now(UTC),
            "print_branch": print_branch,
            "available_templates": sorted(template_set),
            "current_template": current_template,
            "document_user_name": document_user_name,
        }

    @staticmethod
    def _get_tenant_context(tenant_id):
        """Build unified print context for any tenant-scoped document."""
        from services.invoice_profile_service import get_company_print_context
        from utils.tenant_branding import get_print_header_context
        from utils.tenanting import get_active_tenant_id

        tid = tenant_id or get_active_tenant_id(current_user)
        tenant, settings, company = get_company_print_context(tenant_id=tid)
        branding = get_print_header_context(tid, profile=settings)
        ctx = {
            "tenant": tenant,
            "settings": settings,
            "company": company,
            "print_branding": branding,
            "print_tenant_id": tid,
        }
        # Enrich with the full print context. Without a document this yields
        # render-safe defaults; render_print() merges the document-aware pass
        # afterwards, and route-provided keys still override everything.
        ctx.update(
            PrintService.resolve_rich_print_context(
                tenant_id=tid,
                tenant=tenant,
                settings=settings,
                company=company,
            )
        )
        return ctx

    @staticmethod
    def _user_context():
        """Current user info for print metadata."""
        try:
            u = current_user
            return {
                "print_user_name": u.full_name or u.username or "",
                "print_user_id": u.id,
            }
        except Exception:
            return {"print_user_name": "—", "print_user_id": None}

    @staticmethod
    def render_print(template, extra_context=None, tenant_id=None):
        """Render a standalone print template with full tenant context."""
        from flask import render_template

        ctx = PrintService._get_tenant_context(tenant_id)
        ctx.update(PrintService._user_context())
        # Re-resolve with the document from extra_context so QR/amount-in-words
        # etc. reflect the actual document. Explicit route keys are applied
        # last and therefore still win over these computed defaults.
        ctx.update(
            PrintService.resolve_rich_print_context(
                tenant_id=ctx.get("print_tenant_id") or tenant_id,
                tenant=ctx.get("tenant"),
                settings=ctx.get("settings"),
                company=ctx.get("company"),
                extra_context=extra_context,
            )
        )
        if extra_context:
            ctx.update(extra_context)
        return render_template(template, **ctx)

    @staticmethod
    def render_pdf(template, extra_context=None, tenant_id=None, filename="document.pdf"):
        """Render template as PDF bytes using WeasyPrint.

        Returns PDF bytes on success. If WeasyPrint is unavailable or
        rendering fails, falls back to returning the raw HTML encoded as
        UTF-8 bytes so callers always receive a non-empty response.
        Callers should check the ``Content-Type`` header to distinguish
        PDF from HTML fallback output.
        """

        html = PrintService.render_print(template, extra_context, tenant_id)
        try:
            import os
            import re
            from pathlib import Path

            import weasyprint

            html_ready = html
            try:
                static_folder = current_app.static_folder
                if not static_folder:
                    raise ValueError("static folder is not configured")
                root = os.path.abspath(os.path.join(static_folder, os.pardir))
                root_uri = Path(root).as_uri()
                html_ready = re.sub(
                    r'((?:src|href)=")/static/',
                    rf"\1{root_uri}/static/",
                    html,
                )
            except Exception as exc:
                # WeasyPrint resolves URLs in `string=` mode against a base that
                # is not the app root, so the /static/ rewrite above is the only
                # thing making linked stylesheets and images resolve. If it fails
                # we still hand the raw HTML to WeasyPrint, which then silently
                # drops every linked stylesheet and produces a correctly-shaped
                # PDF with none of its formatting. That failure is invisible in the
                # response and in write_pdf's exit status, so it was previously
                # swallowed with no log line at all. Log it where it can be found;
                # do not raise, because callers rely on getting bytes back.
                logger.error(
                    "PDF stylesheet/asset URI rewrite failed (%s); linked /static/ "
                    "resources will be MISSING from the PDF output",
                    exc,
                )
                html_ready = html

            pdf_bytes = weasyprint.HTML(string=html_ready).write_pdf()
            logger.info("PDF generated via WeasyPrint: %s (%d bytes)", filename, len(pdf_bytes))
            return pdf_bytes
        except ImportError:
            logger.warning("WeasyPrint not available, falling back to HTML-only response")
            raise RuntimeError(
                "PDF export requires WeasyPrint to be installed. Please install WeasyPrint for PDF generation."
            )
        except Exception as e:
            logger.error("PDF generation failed: %s", e)
            current_app.logger.error("PDF generation error: %s", e)
            return html.encode("utf-8")

    @staticmethod
    def _json_safe(value):
        """Recursively convert Decimal/datetime values to JSON-serializable primitives."""
        from datetime import date, datetime
        from decimal import Decimal

        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, datetime | date):
            return value.isoformat()
        if isinstance(value, dict):
            return {k: PrintService._json_safe(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [PrintService._json_safe(v) for v in value]
        return value

    @staticmethod
    def create_snapshot(tenant_id, document_type, document_id, reason="print", document=None):
        """Capture an immutable snapshot of a document at print/finalize/amend time."""
        from extensions import db
        from models.document_snapshot import DocumentSnapshot
        from utils.tenant_branding import resolve_tenant_branding

        try:
            entry = PrintService.PRINTABLE_DOCUMENTS.get(document_type)
            if not entry:
                logger.warning("No registry entry for %s, skipping snapshot", document_type)
                return

            if document is None:
                model_cls = PrintService._get_model(entry["model"])
                query = model_cls.query.filter_by(id=document_id)
                if tenant_id is not None:
                    query = query.filter_by(tenant_id=tenant_id)
                document = query.first()

            if document is None:
                logger.warning("Document %s#%d not found for snapshot", document_type, document_id)
                return

            effective_tenant_id = tenant_id
            if effective_tenant_id is None:
                effective_tenant_id = getattr(document, "tenant_id", None)

            try:
                snapshot_data = document.to_dict() if hasattr(document, "to_dict") else {}
                if not snapshot_data:
                    snapshot_data = {c.name: getattr(document, c.name, None) for c in document.__table__.columns}
            except Exception as e:
                logger.warning("Could not serialize document for snapshot: %s", e)
                snapshot_data = {}

            branding = resolve_tenant_branding(effective_tenant_id)

            snap = DocumentSnapshot(
                tenant_id=effective_tenant_id,
                document_type=document_type,
                document_id=document_id,
                snapshot_data=PrintService._json_safe(snapshot_data),
                branding_snapshot=PrintService._json_safe(branding),
                snapshot_reason=reason,
                created_by=PrintService._user_context().get("print_user_id"),
            )
            db.session.add(snap)
            logger.info("Snapshot created: %s #%d (%s)", document_type, document_id, reason)
        except Exception as e:
            logger.warning("Snapshot creation failed (non-blocking): %s", e)

    @staticmethod
    def audit_print(
        tenant_id,
        document_type,
        document_id,
        user_id=None,
        action="print",
        metadata=None,
    ):
        """Record print action in audit log (flush-based for transaction safety)."""
        try:
            from extensions import db
            from models.print_history import PrintHistory

            record = PrintHistory(
                tenant_id=tenant_id,
                user_id=user_id or PrintService._user_context().get("print_user_id"),
                document_type=document_type,
                document_id=document_id,
                action=action,
                meta=metadata or {},
                ip_address=None,
            )
            db.session.add(record)
            db.session.flush()
            logger.info(
                "Print audit recorded: %s #%d by user %s",
                document_type,
                document_id,
                user_id,
            )
        except Exception as e:
            logger.warning("Print audit failed (non-blocking): %s", e)

    @staticmethod
    def bulk_print_documents(documents, template_map, tenant_id=None):
        """Generate HTML for bulk printing multiple documents (all in one print job)."""

        pages_html = []
        for i, doc in enumerate(documents):
            doc_type = doc.get("type")
            tmpl = template_map.get(doc_type)
            if not tmpl:
                continue
            extra = {
                "bulk_print_index": i + 1,
                "bulk_print_total": len(documents),
            }
            extra.update(doc.get("context", {}))
            html = PrintService.render_print(tmpl, extra, tenant_id)
            pages_html.append(html)

        if not pages_html:
            return '<html><body dir="rtl"><p>لا توجد مستندات للطباعة</p></body></html>'

        combined = (
            '<!DOCTYPE html><html dir="rtl" lang="ar"><head><meta charset="UTF-8">'
            "<style>@page{margin:5mm}body{font-family:Tajawal,Arial,sans-serif}"
            ".page-break{page-break-after:always}</style></head><body>"
        )
        for i, page in enumerate(pages_html):
            if i > 0:
                combined += '<div class="page-break"></div>'
            combined += page
        combined += "</body></html>"
        return combined

    # ─── Route-facing scoped fetches ───

    @staticmethod
    def get_document(model_cls, record_id, tenant_id):
        """Fetch a printable document by id with strict tenant scoping.

        tenant_id is REQUIRED. Passing None raises ValueError so callers cannot
        accidentally skip the security boundary. This complements the SQLAlchemy
        ORM listener (utils/tenant_orm.py) with explicit, defense-in-depth filtering.
        """
        if tenant_id is None:
            raise ValueError("tenant_id is required for security")
        return model_cls.query.filter_by(id=record_id, tenant_id=tenant_id).first()

    @staticmethod
    def get_tenant_document(model_cls, doc_id, tenant_id):
        """Strictly tenant-scoped document fetch (bulk print / preview)."""
        return model_cls.query.filter_by(id=doc_id, tenant_id=tenant_id).first()

    @staticmethod
    def get_shipment_for_sale(sale_id, tenant_id):
        """Shipment linked to a sale (tenant-scoped) or None."""
        from models import Shipment

        return Shipment.query.filter_by(sale_id=sale_id, tenant_id=tenant_id).first()

    @staticmethod
    def history_query(tenant_id):
        """Print-history query for a tenant, newest first."""
        from models.print_history import PrintHistory

        return PrintHistory.query.filter_by(tenant_id=tenant_id).order_by(PrintHistory.created_at.desc())

    @staticmethod
    def list_recent_history(tenant_id, limit=20):
        """Most recent print-history records for a tenant."""
        from models.print_history import PrintHistory

        return (
            PrintHistory.query.filter_by(tenant_id=tenant_id)
            .order_by(PrintHistory.created_at.desc())
            .limit(limit)
            .all()
        )
