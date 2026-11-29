"""Real coverage tests for services/print_service.py.

Exercises template resolution, the render-safe rich context, the PDF facade,
snapshot/audit fallbacks and the tenant-scoped fetch helpers.  Flask and DB
boundaries are mocked; the service methods themselves are executed.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

MODULE = "services.print_service"


class _BrokenUser:
    @property
    def full_name(self):
        raise RuntimeError("no user")


class TestTemplateResolution:
    def test_invoice_template_selection(self):
        from services.print_service import PrintService

        settings = SimpleNamespace(active_template="gulf")
        with patch("services.invoice_profile_service.resolve_print_profile", return_value=settings) as resolve:
            assert PrintService.resolve_template("sale", 1) == "invoices/gulf.html"
            assert PrintService.resolve_template("sale", 1, "classic") == "invoices/classic.html"
            assert PrintService.resolve_template("sale", 1, "not-a-template") == "invoices/gulf.html"
        resolve.assert_called_with(1)

        with patch("services.invoice_profile_service.resolve_print_profile", return_value=None):
            assert PrintService.resolve_template("sale", None) == "invoices/modern.html"

    def test_receipt_payment_and_registry_templates(self):
        from services.print_service import PrintService

        settings = SimpleNamespace(active_template="minimal")
        with patch("services.invoice_profile_service.resolve_print_profile", return_value=settings):
            assert PrintService.resolve_template("receipt", 1) == "receipts/minimal.html"
            assert PrintService.resolve_template("payment", 1, "payment_voucher") == "receipts/payment_voucher.html"
            assert PrintService.resolve_template("purchase", 1) == "purchases/print.html"
            assert PrintService.resolve_template("mystery", 1) == "invoices/modern.html"

    def test_get_model(self):
        from services.print_service import PrintService

        assert PrintService._get_model("Sale").__name__ == "Sale"


class TestRichContext:
    def _context(self, **kwargs):
        from services.print_service import PrintService

        defaults = {
            "tenant_id": 1,
            "tenant": SimpleNamespace(name_ar="شركتنا"),
            "settings": SimpleNamespace(active_template="modern", enable_qr_code=False, company_name_ar="الشركة"),
            "company": {"name_ar": "الشركة"},
            "extra_context": {},
        }
        defaults.update(kwargs)
        return PrintService.resolve_rich_print_context(**defaults)

    def test_profile_failure_and_document_discovery(self):
        from services.print_service import PrintService

        doc = SimpleNamespace(currency="USD", total_amount=Decimal("10"), branch_id=None)
        with patch("services.invoice_profile_service.get_company_print_context", side_effect=RuntimeError("db down")):
            ctx = PrintService.resolve_rich_print_context(extra_context={"sale": doc}, tenant_id=1)
        assert ctx["available_templates"] == sorted(PrintService.INVOICE_TEMPLATES)
        assert ctx["current_template"] == "modern"
        assert ctx["document_user_name"] == ""

    def test_amount_in_words_failure_is_non_blocking(self):
        with patch("utils.number_to_arabic.number_to_arabic_words", side_effect=RuntimeError("bad amount")):
            ctx = self._context(
                document=SimpleNamespace(
                    currency="AED", total_amount=Decimal("10"), seller=SimpleNamespace(full_name="Seller")
                ),
                document_type="sale",
            )
        assert ctx["amount_in_words"] == ""
        assert ctx["document_user_name"] == "Seller"

    def test_branch_lookup_failure_is_non_blocking(self):
        branch_query = MagicMock()
        branch_query.filter_by.return_value.first.side_effect = RuntimeError("db down")
        with patch("models.Branch.query", branch_query):
            ctx = self._context(
                document=SimpleNamespace(currency="AED", total_amount=Decimal("10"), branch_id=3),
                document_type="receipt",
            )
        assert ctx["print_branch"] is None

    def test_default_currency_failure_falls_back_to_system(self):
        with (
            patch("utils.currency_utils.resolve_default_currency", side_effect=RuntimeError("no currency")),
            patch("utils.currency_utils.get_system_default_currency", return_value="USD") as system,
        ):
            ctx = self._context(
                document=SimpleNamespace(currency=None, total_amount=Decimal("10")),
                document_type="receipt",
            )
        assert ctx["amount_in_words"] is not None
        system.assert_called_once()

    def test_qr_date_and_company_name_fallbacks(self):
        class _BadDate:
            def strftime(self, _fmt):
                raise RuntimeError("bad date")

        settings = SimpleNamespace(active_template="modern", enable_qr_code=True, company_name_ar=None)
        doc = SimpleNamespace(
            id=16,
            sale_number="S-16",
            sale_date=_BadDate(),
            currency="AED",
            total_amount=Decimal("10"),
        )
        with (
            patch(
                "services.document_verification_service.DocumentVerificationService.get_or_create_verification",
                return_value=None,
            ),
            patch("utils.qr_generator.generate_qr_data_url", return_value="data") as gen,
        ):
            ctx = self._context(
                tenant=SimpleNamespace(name_ar="Tenant AR"),
                settings=settings,
                company={},
                document=doc,
                document_type="sale",
            )
        assert ctx["qr_data_url"] == "data"
        assert gen.call_args.args[0]["co"] == "Tenant AR"
        assert gen.call_args.args[0]["d"] == ""

        with (
            patch(
                "services.document_verification_service.DocumentVerificationService.get_or_create_verification",
                return_value=None,
            ),
            patch("utils.qr_generator.generate_qr_data_url", return_value="data") as gen,
        ):
            self._context(
                tenant=SimpleNamespace(name_ar=None),
                settings=settings,
                company={},
                document=doc,
                document_type="sale",
            )
        assert gen.call_args.args[0]["co"] == ""

    def test_document_user_display_name_and_username_fallback(self):
        user = SimpleNamespace(get_display_name=lambda lang: f"Named-{lang}")
        ctx = self._context(
            document=SimpleNamespace(currency="AED", amount=Decimal("5"), user=user),
            document_type="payment",
        )
        assert ctx["document_user_name"] == "Named-ar"

        user2 = SimpleNamespace(username="alias")
        ctx = self._context(
            document=SimpleNamespace(currency="AED", amount=Decimal("5"), user=user2),
            document_type="payment",
        )
        assert ctx["document_user_name"] == "alias"

    def test_qr_verification_token_and_fallback(self):
        settings = SimpleNamespace(active_template="modern", enable_qr_code=True, company_name_ar=None)
        doc = SimpleNamespace(
            id=15,
            sale_number="S-15",
            sale_date=datetime(2026, 9, 30),
            currency="AED",
            total_amount=Decimal("10"),
            branch_id=None,
        )
        tenant = SimpleNamespace(name_ar="Tenant AR")
        with (
            patch(
                "services.document_verification_service.DocumentVerificationService.get_or_create_verification",
                return_value=SimpleNamespace(public_token="tok"),
            ) as verify,
            patch("utils.qr_generator.generate_qr_data_url", return_value="data:image/png;base64,AAA") as gen,
            patch("flask.url_for", return_value="https://example/verify/tok"),
        ):
            ctx = self._context(tenant=tenant, settings=settings, document=doc, document_type="sale")
        assert ctx["qr_data_url"] == "data:image/png;base64,AAA"
        verify.assert_called_once_with("sale", 15, 1)
        assert "verify/tok" in gen.call_args.args[0]

        with (
            patch(
                "services.document_verification_service.DocumentVerificationService.get_or_create_verification",
                return_value=SimpleNamespace(public_token=None),
            ),
            patch("utils.qr_generator.generate_qr_data_url", return_value="data:fallback") as gen,
        ):
            ctx = self._context(tenant=tenant, settings=settings, document=doc, document_type="sale")
        assert ctx["qr_data_url"] == "data:fallback"
        assert isinstance(gen.call_args.args[0], dict)

        with patch(
            "services.document_verification_service.DocumentVerificationService.get_or_create_verification",
            side_effect=RuntimeError("no verification service"),
        ):
            ctx = self._context(tenant=tenant, settings=settings, document=doc, document_type="sale")
        assert ctx["qr_data_url"] == ""


class TestRenderFacade:
    def test_tenant_and_user_context(self):
        from services.print_service import PrintService

        with (
            patch(
                "services.invoice_profile_service.get_company_print_context",
                return_value=(SimpleNamespace(), SimpleNamespace(), {}),
            ),
            patch("utils.tenant_branding.get_print_header_context", return_value={"brand": 1}),
            patch("utils.tenanting.get_active_tenant_id", return_value=1),
            patch.object(PrintService, "resolve_rich_print_context", return_value={"amount_in_words": ""}),
        ):
            ctx = PrintService._get_tenant_context(None)
        assert ctx["print_tenant_id"] == 1 and ctx["print_branding"] == {"brand": 1}

        with patch(f"{MODULE}.current_user", SimpleNamespace(full_name="", username="user", id=5)):
            assert PrintService._user_context() == {"print_user_name": "user", "print_user_id": 5}
        with patch(f"{MODULE}.current_user", _BrokenUser()):
            assert PrintService._user_context() == {"print_user_name": "—", "print_user_id": None}

    def test_render_print_merges_context_in_priority_order(self):
        from services.print_service import PrintService

        with (
            patch.object(PrintService, "_get_tenant_context", return_value={"a": 1}),
            patch.object(PrintService, "_user_context", return_value={"print_user_id": 9}),
            patch.object(PrintService, "resolve_rich_print_context", return_value={"amount_in_words": "one"}),
            patch("flask.render_template", return_value="HTML") as render,
        ):
            assert PrintService.render_print("invoices/modern.html", {"a": 99}) == "HTML"
        assert render.call_args.kwargs["a"] == 99
        assert render.call_args.kwargs["print_user_id"] == 9
        assert render.call_args.kwargs["amount_in_words"] == "one"

    def test_render_pdf_success_import_error_and_generic_failure(self):
        import sys

        from services.print_service import PrintService

        weasy = SimpleNamespace(HTML=MagicMock())
        weasy.HTML.return_value.write_pdf.return_value = b"%PDF-1.4"
        with (
            patch.object(PrintService, "render_print", return_value='<link href="/static/a.css">'),
            patch.dict(sys.modules, {"weasyprint": weasy}),
        ):
            assert PrintService.render_pdf("doc.html") == b"%PDF-1.4"

        with (
            patch.object(PrintService, "render_print", return_value="HTML"),
            patch.dict(sys.modules, {"weasyprint": None}),
        ):
            try:
                PrintService.render_pdf("doc.html")
            except RuntimeError as exc:
                assert "WeasyPrint" in str(exc)
            else:
                raise AssertionError("expected RuntimeError when WeasyPrint is unavailable")

        failing = SimpleNamespace(HTML=MagicMock(side_effect=RuntimeError("render failed")))
        with (
            patch.object(PrintService, "render_print", return_value="<b>HTML</b>"),
            patch.dict(sys.modules, {"weasyprint": failing}),
        ):
            assert PrintService.render_pdf("doc.html") == b"<b>HTML</b>"

    def test_render_pdf_asset_rewrite_failure_is_non_blocking(self):
        import sys

        from services.print_service import PrintService

        weasy = SimpleNamespace(HTML=MagicMock())
        weasy.HTML.return_value.write_pdf.return_value = b"%PDF"
        with (
            patch.object(PrintService, "render_print", return_value="HTML"),
            patch.dict(sys.modules, {"weasyprint": weasy}),
            patch(f"{MODULE}.current_app", SimpleNamespace(static_folder=None, logger=MagicMock())),
        ):
            assert PrintService.render_pdf("doc.html") == b"%PDF"
        assert '<link href="/static/' not in weasy.HTML.call_args.kwargs.get("string", "")

    def test_json_safe(self):
        from services.print_service import PrintService

        assert PrintService._json_safe(Decimal("1.5")) == 1.5
        assert PrintService._json_safe(datetime(2026, 9, 30, tzinfo=UTC)) == "2026-09-30T00:00:00+00:00"
        assert PrintService._json_safe(date(2026, 9, 30)) == "2026-09-30"
        assert PrintService._json_safe({"a": (Decimal("2"), [Decimal("3")])}) == {"a": [2.0, [3.0]]}
        assert PrintService._json_safe("plain") == "plain"


class TestSnapshotAuditAndBulk:
    def test_snapshot_guards(self):
        from services.print_service import PrintService

        with patch.object(PrintService, "_user_context", return_value={"print_user_id": 1}):
            PrintService.create_snapshot(1, "not-registered", 5)

        query = MagicMock()
        query.filter_by.return_value.first.return_value = None
        with patch.object(PrintService, "_get_model", return_value=SimpleNamespace(query=query)):
            PrintService.create_snapshot(1, "sale", 5)

        with (
            patch("models.document_snapshot.DocumentSnapshot") as snap_cls,
            patch("utils.tenant_branding.resolve_tenant_branding", return_value={"brand": "x"}),
            patch("extensions.db.session.add") as add,
            patch.object(PrintService, "_user_context", return_value={"print_user_id": 7}),
        ):
            doc = SimpleNamespace(to_dict=lambda: {"id": 5, "amount": Decimal("10")}, tenant_id=1)
            PrintService.create_snapshot(1, "sale", 5, document=doc)
            add.assert_called_once()
            assert snap_cls.call_args.kwargs["snapshot_data"]["amount"] == 10.0

        with (
            patch("models.document_snapshot.DocumentSnapshot"),
            patch("utils.tenant_branding.resolve_tenant_branding", side_effect=RuntimeError("branding down")),
        ):
            PrintService.create_snapshot(None, "sale", 5, document=SimpleNamespace(tenant_id=3, to_dict=lambda: {}))

    def test_audit_print_success_and_failure(self):
        from services.print_service import PrintService

        with (
            patch("models.print_history.PrintHistory") as history,
            patch("extensions.db.session.add"),
            patch("extensions.db.session.flush"),
        ):
            PrintService.audit_print(1, "sale", 5, user_id=3)
            history.assert_called_once()
            assert history.call_args.kwargs["user_id"] == 3

        with patch("models.print_history.PrintHistory", side_effect=RuntimeError("no table")):
            PrintService.audit_print(1, "sale", 5, user_id=3)

    def test_bulk_print_documents(self):
        from services.print_service import PrintService

        assert "لا توجد مستندات" in PrintService.bulk_print_documents([], {})
        docs = [
            {"type": "sale", "context": {"n": 1}},
            {"type": "unknown", "context": {}},
            {"type": "receipt", "context": {"n": 2}},
        ]
        with patch.object(PrintService, "render_print", side_effect=lambda tmpl, extra, tid: f"<p>{extra['n']}</p>"):
            html = PrintService.bulk_print_documents(docs, {"sale": "s.html", "receipt": "r.html"})
        assert html.count('<div class="page-break"></div>') == 1
        assert "<p>1</p>" in html and "<p>2</p>" in html


class TestScopedFetches:
    def test_get_document_requires_tenant(self):
        from services.print_service import PrintService

        with pytest.raises(ValueError, match="tenant_id is required"):
            PrintService.get_document(MagicMock(), 5, None)
        model = MagicMock()
        PrintService.get_document(model, 5, 1)
        model.query.filter_by.assert_called_once_with(id=5, tenant_id=1)

    def test_other_scoped_fetches(self):
        from services.print_service import PrintService

        model = MagicMock()
        PrintService.get_tenant_document(model, 5, 1)
        model.query.filter_by.assert_called_once_with(id=5, tenant_id=1)

        with patch("models.Shipment.query") as q:
            PrintService.get_shipment_for_sale(5, 1)
            q.filter_by.assert_called_once_with(sale_id=5, tenant_id=1)

        with patch("models.print_history.PrintHistory.query") as q:
            q.filter_by.return_value = q
            q.order_by.return_value = q
            PrintService.history_query(1)
            assert q.filter_by.call_args.kwargs == {"tenant_id": 1}
            q.limit.return_value = q
            q.all.return_value = []
            assert PrintService.list_recent_history(1, limit=5) == []
            q.all.return_value = [MagicMock(), MagicMock()]
            assert len(PrintService.list_recent_history(1)) == 2
