"""Regression guards for unified print-document integrity.

These assert the structural contracts that an accounting document must keep:
no variant silently empties the base body, no duplicated audit/amount blocks,
and no hardcoded base/transaction currency mismatch.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "templates"


def _read(rel: str) -> str:
    return (TEMPLATES / rel).read_text(encoding="utf-8")


def test_receipt_variants_do_not_override_unified_body():
    for name in ("modern", "classic", "gulf", "minimal", "simple"):
        text = _read(f"receipts/{name}.html")
        block = "{% block content %}{{ super() }}{% endblock %}"
        assert block in text, f"{name}: receipt body is overridden (blank print)"


def test_invoice_base_has_single_notes_and_single_meta_line():
    text = _read("invoices/_base.html")
    assert text.count("<p>{{ sale.notes }}</p>") == 1, "invoice notes rendered twice"
    assert "print_meta_line" not in text, "layout already renders the audit meta line"


def test_receipt_base_has_single_meta_line_and_single_watermark():
    text = _read("receipts/_base.html")
    assert "print_meta_line" not in text, "layout already renders the audit meta line"
    assert text.count("{# Watermark #}") == 0 or text.count("watermark-img") == 1


def test_amount_words_rendered_once_by_shared_partial():
    qr = _read("partials/print_unified_amount_qr.html")
    assert "_display_amount_words" in qr
    receipt = _read("receipts/_base.html")
    assert "amount_words=none" in receipt, "amount box must not duplicate the QR partial words"


def test_standalone_print_pages_load_the_handler_script():
    handlers = _read("partials/print_handlers.html")
    assert "print-handlers.js" in handlers, "Print/Back buttons are dead without the handler"


def test_base_print_has_no_duplicate_page_rule():
    base = _read("layouts/base_print.html")
    assert "@page {" not in base, "@page rule must be owned by partials/print_styles.html"


def test_receipt_uses_transaction_amount_not_base_amount():
    base = _read("receipts/_base.html")
    assert "amount=receipt.amount" in base
    assert "amount=receipt.base_amount" not in base


def test_cheque_prints_bank_number_and_matching_currency():
    cheque = _read("printing/cheque.html")
    assert "cheque.cheque_bank_number" in cheque
    assert "format_currency(cheque.amount, cheque.currency" in cheque


def test_supplier_statement_does_not_shadow_translation_helper():
    text = _read("suppliers/statement.html")
    assert "{% for t in transactions %}" not in text
    assert "{{ _('Pending') }}" in text
