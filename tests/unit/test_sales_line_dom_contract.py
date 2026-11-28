"""The generated sale line must satisfy both consumers of its DOM.

``sales-enhanced.js`` generates the line markup; ``ai-sales.js`` (a separate,
independently loaded script) binds to ``#unit_price_<n>`` and
``#stock_alert_<n>`` with ``data-line-index``, while the enhanced script owns
``#price_<n>``, ``#line_info_<n>``/``#stock_<n>`` and ``data-index``. Neither file
may break the other's selectors when a line is added or removed, so both
selector families are asserted here as a source-level smoke test.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENHANCED = (ROOT / "static/js/sales-enhanced.js").read_text(encoding="utf-8")
LEGACY = (ROOT / "static/js/sales.js").read_text(encoding="utf-8")
AI = (ROOT / "static/js/ai-sales.js").read_text(encoding="utf-8")
CREATE_TEMPLATE = (ROOT / "templates/sales/create.html").read_text(encoding="utf-8")


def test_generated_line_emits_both_price_selector_families():
    assert 'id="price_${salesLineIndex}"' in ENHANCED
    assert 'id="unit_price_${salesLineIndex}"' in ENHANCED
    assert 'data-price-alias-for="${salesLineIndex}"' in ENHANCED
    # ai-sales.js writes the alias and fires change; the enhanced script must
    # promote that value into the input it owns and recalculate.
    assert 'event.target.matches("[data-price-alias-for]")' in ENHANCED
    assert "$real.val(event.target.value)" in ENHANCED


def test_generated_line_emits_both_stock_selector_families():
    assert 'id="line_info_${salesLineIndex}"' in ENHANCED
    assert 'id="stock_${salesLineIndex}"' in ENHANCED
    assert 'id="stock_alert_${salesLineIndex}"' in ENHANCED
    assert 'id="market_info_${salesLineIndex}"' in ENHANCED


def test_generated_controls_carry_both_index_attributes():
    assert 'data-index="${salesLineIndex}" data-line-index="${salesLineIndex}"' in ENHANCED
    assert '.product-select[data-line-index="${lineIndex}"]' in AI
    assert '$(this).data("line-index")' in AI


def test_customer_change_uses_real_line_index_not_array_position():
    # ai-sales.js cannot be edited here; every product select it iterates must
    # therefore expose a trustworthy data-line-index, and removal must not
    # shift later lines down in the DOM (which would make its positional
    # .each() loop target the wrong #unit_price_<n>).
    assert 'data-line-index="${salesLineIndex}"' in ENHANCED
    assert 'removeClass("product-line")' in ENHANCED
    # Removal keeps a nameless, disabled select at the old DOM position so
    # ai-sales.js's positional .each() loop cannot shift later lines. Assert
    # the new selectors/attributes rather than the old single-line string.
    assert 'attr("id", `line_${index}_removed`)' in ENHANCED
    assert '$(\'<select class="product-select" disabled' in ENHANCED


def test_line_controls_have_associated_labels():
    for field in ("product", "qty", "price", "discount", "warranty_start", "warranty_end"):
        assert f'for="{field}_${{salesLineIndex}}"' in ENHANCED


def test_only_one_totals_engine_runs_on_the_sales_form():
    assert "window._SERVER_TOTALS_AUTHORITATIVE = true" in ENHANCED
    assert "window._SERVER_TOTALS_AUTHORITATIVE === true" in LEGACY


def test_every_exchange_rate_write_is_repriced():
    assert "function _fxRepriceAndAudit()" in ENHANCED
    assert '"sales:exchange-rate-changed"' in ENHANCED
    assert '"ai:exchange-rate-changed"' in ENHANCED
    assert "attributeFilter" in ENHANCED
    assert "setInterval(" in ENHANCED


def test_preview_payload_matches_the_posted_invoice_inputs():
    assert "if (productValue) line.product_id = Number(productValue)" in ENHANCED
    assert "prices_include_vat:" in ENHANCED
    # A blank tax field means "server decides"; the preview sends null so it
    # matches the posted invoice instead of suppressing VAT locally.
    assert 'const tax_rate =\n\t\t\trawTax === "" || rawTax === null || rawTax === undefined ? null' in ENHANCED
    assert "signal: _totalsAbort.signal" in ENHANCED
    assert 'id="preview_tax"' in CREATE_TEMPLATE
    assert 'id="prices_include_vat"' in CREATE_TEMPLATE
