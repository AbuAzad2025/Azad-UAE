// Tenant currency config for unified display

/* global SmartSelectors */

var TENANT_BASE_CURRENCY = window.TENANT_BASE_CURRENCY || window._FX_FALLBACK_BASE || "ILS";
window.TENANT_BASE_CURRENCY = TENANT_BASE_CURRENCY;
var TENANT_CURRENCY_SYMBOL = window.TENANT_CURRENCY_SYMBOL || window._CURRENCY_SYMBOL || "₪";
window.TENANT_CURRENCY_SYMBOL = TENANT_CURRENCY_SYMBOL;
var PURCHASE_LABELS = window.PURCHASE_LABELS || window._PURCHASE_LABELS || {};
window.PURCHASE_LABELS = PURCHASE_LABELS;

// Server-injected translations (static/js/i18n.js). Fall back to the current
// Arabic copy when a key has not been translated yet.
function purchaseT(key, fallback) {
	const value = typeof window.t === "function" ? window.t(key) : key;
	return value && value !== key ? value : fallback;
}

// Toastr is not bundled in this project — fall back to a blocking alert.
function notify(kind, message) {
	if (window.toastr && typeof window.toastr[kind] === "function") {
		window.toastr[kind](message);
	} else {
		window.alert(message);
	}
}
/* purchaseLineIndex scoped per file to avoid cross-page collision with sales */

// Escape untrusted server-provided fields before interpolation into Select2
// option/template HTML (defense against stored XSS via product names/SKUs).
function azadEsc(v) {
	return String(v == null ? "" : v)
		.replace(/&/g, "&amp;")
		.replace(/</g, "&lt;")
		.replace(/>/g, "&gt;")
		.replace(/"/g, "&quot;")
		.replace(/'/g, "&#39;");
}

var purchaseLineIndex = window.purchaseLineIndex || 0;
window.purchaseLineIndex = purchaseLineIndex;

// =====================================

// إضافة سطر منتج جديد

// =====================================

function addLine() {
	const html = `

    <div class="product-line mb-3 p-3 ic-1" id="line_${purchaseLineIndex}">

      <div class="row align-items-end">

        

        <div class="col-md-4">

          <label class="small" for="line_${purchaseLineIndex}_product_id"><i class="fas fa-box"></i> ${purchaseT("Product", "المنتج")}</label>

          <select name="lines[${purchaseLineIndex}][product_id]" 

                  id="line_${purchaseLineIndex}_product_id"

                  class="form-control product-select line-product" 

                  data-line="${purchaseLineIndex}" required aria-label="lines[${purchaseLineIndex}][product id]">

            <option value="">${purchaseT("None", "بلا")}</option>

          </select>

        </div>

        

        

        <div class="col-md-2">

          <label class="small" for="line_${purchaseLineIndex}_quantity"><i class="fas fa-sort-numeric-up"></i> ${purchaseT("Quantity", "الكمية")}</label>

          <input type="number" name="lines[${purchaseLineIndex}][quantity]" 

                 id="line_${purchaseLineIndex}_quantity"

                 class="form-control line-quantity" data-line="${purchaseLineIndex}"

                 placeholder="${PURCHASE_LABELS.quantity || purchaseT("Quantity", "الكمية")}" value="1" step="0.01" min="0.01" required>

        </div>

        

        

        <div class="col-md-2">

          <label class="small" for="line_${purchaseLineIndex}_unit_cost"><i class="fas fa-dollar-sign"></i> ${purchaseT("Cost", "التكلفة")}</label>

          <input type="number" name="lines[${purchaseLineIndex}][unit_cost]" 

                 id="line_${purchaseLineIndex}_unit_cost"

                 class="form-control line-cost" data-line="${purchaseLineIndex}"

                 placeholder="0.00" step="0.01" min="0" required>

        </div>

        

        

        <div class="col-md-2">

          <label class="small" for="line_${purchaseLineIndex}_discount"><i class="fas fa-percentage"></i> ${purchaseT("Discount", "الخصم")}%</label>

          <input type="number" name="lines[${purchaseLineIndex}][discount_percent]" 

                 id="line_${purchaseLineIndex}_discount"

                 class="form-control line-discount" data-line="${purchaseLineIndex}"

                 placeholder="0" value="0" step="0.01" min="0" max="100">

        </div>

        

        

        <div class="col-md-1">

          <label class="small" for="line_total_${purchaseLineIndex}"><i class="fas fa-equals"></i> ${purchaseT("Total", "المجموع")}</label>

          <input type="text" class="form-control line-total bg-light" 

                 id="line_total_${purchaseLineIndex}" data-line="${purchaseLineIndex}" value="0.00" readonly aria-label="line total ${purchaseLineIndex}">

        </div>

        

        

        <div class="col-md-1">

          <button type="button" class="btn btn-danger btn-block" 

                  data-purchase-remove data-index="${purchaseLineIndex}" title="${PURCHASE_LABELS.delete || purchaseT("Delete", "حذف")}" aria-label="${PURCHASE_LABELS.delete || purchaseT("Delete", "حذف")}">

            <i class="fas fa-trash"></i>

          </button>

        </div>

      </div>

      <div class="row mt-2 serial-row" id="serial_row_${purchaseLineIndex}" style="display:none;">

        <div class="col-md-12">

          <label class="small" for="line_${purchaseLineIndex}_serials"><i class="fas fa-barcode"></i> أرقام السيريال / IMEI <small class="text-muted">(واحد لكل سطر)</small></label>

          <textarea name="lines[${purchaseLineIndex}][serials]" id="line_${purchaseLineIndex}_serials"

                    class="form-control serial-textarea" rows="2"

                    placeholder="SN001&#10;SN002" data-line="${purchaseLineIndex}"></textarea>

        </div>

      </div>

    </div>

  `;

	$("#linesContainer").append(html);

	// تفعيل Select2 للمنتج باستخدام الفلتر الذكي

	const $productSelect = $(`select[name="lines[${purchaseLineIndex}][product_id]"]`);

	// استخدام نفس التكوين من customer-select.js

	if (window.SmartSelectors) {
		window.SmartSelectors.initProducts($productSelect[0]);
	} else {
		// Fallback: تكوين يدوي

		$productSelect.select2({
			ajax: {
				url: window._API_SEARCH_URL || undefined,

				dataType: "json",

				delay: 250,

				data: (params) => ({
					q: params.term || "",

					type: "products",

					purpose: "purchase",

					warehouse_id: $("#warehouse_id").val() || "",

					page: params.page || 1,
				}),

				processResults: (data) => ({
					results: data.results.map((p) => ({
						id: p.id,

						text: azadEsc(p.name),

						name: azadEsc(p.name),

						sku: azadEsc(p.sku),

						cost_price: p.cost_price || 0,

						current_stock: p.current_stock || 0,
					})),

					pagination: { more: data.has_more || false },
				}),

				cache: true,
			},

			placeholder: "ابحث عن منتج...",

			allowClear: true,

			minimumInputLength: 0,

			dir: "rtl",

			width: "100%",

			language: "ar",

			templateResult: (p) => {
				if (p.loading) return "جاري البحث...";

				if (!p.id) return p.text;

				const stockIcon = (p.current_stock || 0) > 0 ? "✅" : "❌";

				const stockClass = (p.current_stock || 0) > 0 ? "text-success" : "text-danger";

				return $(`

          <div class="ic-2">

            <div class="d-flex justify-content-between">

              <div>

                <strong>📦 ${p.text}</strong>

                <br><small class="text-muted">SKU: ${p.sku || "-"}</small>

              </div>

              <div class="text-left">

                <small><strong>${(p.cost_price || 0).toFixed(2)} ${TENANT_CURRENCY_SYMBOL}</strong></small>

                <br><small class="${stockClass}">${stockIcon} ${p.current_stock || 0}</small>

              </div>

            </div>

          </div>

        `);
			},

			templateSelection: (p) => (p.id ? `📦 ${p.text}` : p.text),
		});
	}

	$productSelect.on("select2:select", (e) => {
		const data = e.params.data;

		if (data?.cost_price) {
			$(`.line-cost[data-line="${purchaseLineIndex}"]`).data(
				"base-cost",
				parseFloat(data.cost_price) || 0,
			);

			updateLineCosts();
		}

		if (data?.has_serial_number) {
			$(`#serial_row_${purchaseLineIndex}`).show();
		} else {
			$(`#serial_row_${purchaseLineIndex}`).hide();
		}
	});

	purchaseLineIndex++;

	$("#line_count").val(purchaseLineIndex);
}

// =====================================

// حذف سطر

// =====================================

function _removeLine(index) {
	$(`#line_${index}`).remove();

	void calculateTotals();
}

// Expose key functions for testability (imported via vitest for coverage)
window.azadEsc = azadEsc;
window.notify = notify;
window.addLine = addLine;
window.calculateLineTotal = calculateLineTotal;
window.calculateTotals = calculateTotals;
window.calculateTotalsClientSide = calculateTotalsClientSide;
window._purchaseClientSideFallback = _purchaseClientSideFallback;
window.updateLineCosts = updateLineCosts;
window.removeLine = _removeLine;

// Strict CSP blocks inline event-handler attributes generated into innerHTML.
document.addEventListener("click", (event) => {
	const button = event.target.closest("[data-purchase-remove]");
	if (!button) return;
	event.preventDefault();
	_removeLine(Number(button.getAttribute("data-index")));
});

// =====================================

// حساب إجمالي السطر

// =====================================

function calculateLineTotal(index) {
	const qty = parseFloat($(`.line-quantity[data-line="${index}"]`).val()) || 0;

	const cost = parseFloat($(`.line-cost[data-line="${index}"]`).val()) || 0;

	const discount = parseFloat($(`.line-discount[data-line="${index}"]`).val()) || 0;

	const subtotal = qty * cost;

	const discountAmount = subtotal * (discount / 100);

	const total = subtotal - discountAmount;

	$(`#line_total_${index}`).val(total.toFixed(2));
}

// =====================================

// حساب إجمالي الفاتورة - Backend Calculation

// =====================================

let _purchaseTotalsServerDown = false;

// Warn once per outage episode instead of spamming a notify on every keystroke.
async function _purchaseClientSideFallback() {
	if (!_purchaseTotalsServerDown) {
		_purchaseTotalsServerDown = true;
		notify(
			"warning",
			"⚠️ تعذر الاتصال بالخادم — تم حساب الإجماليات محلياً وقد تختلف عن الحساب الرسمي",
		);
	}
	await calculateTotalsClientSide();
}

// One payload for both the live preview and the retry fallback. The backend
// derives the tax category and excise rate from each product_id, so omitting
// it made the preview disagree with the posted document.
function _rawNumberValue(selector) {
	const raw = $(selector).val();
	return raw === undefined || raw === null ? "" : String(raw);
}

function _purchaseCalculationPayload() {
	const lines = [];

	$(".product-line").each(function () {
		const lineId = $(this).attr("id") || "";

		const lineNumber = lineId.split("_")[1];

		const qty = parseFloat($(`.line-quantity[data-line="${lineNumber}"]`).val()) || 0;

		const cost = parseFloat($(`.line-cost[data-line="${lineNumber}"]`).val()) || 0;

		const discount = parseFloat($(`.line-discount[data-line="${lineNumber}"]`).val()) || 0;

		if (qty > 0 || cost > 0) {
			lines.push({
				product_id: $(`.line-product[data-line="${lineNumber}"]`).val() || null,
				quantity: qty,
				unit_cost: cost,
				discount_percent: discount,
			});
		}
	});

	return {
		lines: lines,
		tax_rate: parseFloat($("#tax_rate").val()) || 0,
		freight: parseFloat($("#freight").val()) || 0,
		insurance: parseFloat($("#insurance").val()) || 0,
		// Blank means "derive the statutory default" — do not coerce to 0.
		customs_duty: _rawNumberValue("#customs_duty"),
		excise_amount: _rawNumberValue("#excise_amount"),
		other_landed_cost: parseFloat($("#other_landed_cost").val()) || 0,
		discount_amount: parseFloat($("#discount_amount").val()) || 0,
		is_import: $("#input_is_import").is(":checked"),
		prices_include_vat: window._PRICES_INCLUDE_VAT || false,
	};
}

async function calculateTotals() {
	try {
		const response = await fetch(window._PURCHASE_CALC_URL, {
			method: "POST",

			headers: {
				"Content-Type": "application/json",
			},

			body: JSON.stringify(_purchaseCalculationPayload()),
		});

		const result = await response.json();

		if (result.success) {
			_purchaseTotalsServerDown = false;

			// تحديث الواجهة

			$("#summary_subtotal").text(`${result.subtotal.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);

			$("#summary_tax").text(`${result.tax_amount.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);

			if (result.landed_cost !== undefined) {
				$("#summary_landed_cost").text(
					`${result.landed_cost.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`,
				);
			}

			$("#summary_total").text(`${result.total.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);
		} else {
			// Fallback to client-side

			await _purchaseClientSideFallback();
		}
	} catch (_error) {
		// Fallback to client-side

		await _purchaseClientSideFallback();
	}
}

// Fallback: حساب محلي

async function calculateTotalsClientSide() {
	let subtotal = 0;
	const $productLines = $(".product-line");
	$productLines.each(function () {
		const lineId = $(this).attr("id");
		const lineNumber = lineId.split("_")[1];
		const qty = parseFloat($(`.line-quantity[data-line="${lineNumber}"]`).val()) || 0;
		const cost = parseFloat($(`.line-cost[data-line="${lineNumber}"]`).val()) || 0;
		const discount = parseFloat($(`.line-discount[data-line="${lineNumber}"]`).val()) || 0;
		const lineSubtotal = qty * cost;
		const lineDiscountAmount = lineSubtotal * (discount / 100);
		const lineTotal = lineSubtotal - lineDiscountAmount;
		$(`#line_total_${lineNumber}`).val(lineTotal.toFixed(2));
		subtotal += lineTotal;
	});
	const taxRate = parseFloat($("#tax_rate").val()) || 0;
	const freight = parseFloat($("#freight").val()) || 0;
	const insurance = parseFloat($("#insurance").val()) || 0;
	const customsDuty = parseFloat($("#customs_duty").val()) || 0;
	const otherLanded = parseFloat($("#other_landed_cost").val()) || 0;
	const landedTotal = freight + insurance + customsDuty + otherLanded;
	try {
		const r = await fetch(window._PURCHASE_CALC_URL || "/purchases/api/calculate-totals", {
			method: "POST",
			headers: { "Content-Type": "application/json" },
			credentials: "same-origin",
			body: JSON.stringify(_purchaseCalculationPayload()),
		});
		const response = await r.json();
		const data = response?.data ? response.data : response;
		if (response.success) {
			const $summarySubtotal = $("#summary_subtotal");
			const $summaryTax = $("#summary_tax");
			const $summaryLandedCost = $("#summary_landed_cost");
			const $summaryTotal = $("#summary_total");
			$summarySubtotal.text(`${data.subtotal.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);
			$summaryTax.text(`${data.tax_amount.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);
			$summaryLandedCost.text(`${data.landed_cost.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);
			$summaryTotal.text(`${data.total.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);
			return;
		}
	} catch (_) {}
	const taxAmount = subtotal * (taxRate / 100);
	const total = subtotal + taxAmount + landedTotal;
	const $summarySubtotal = $("#summary_subtotal");
	const $summaryTax = $("#summary_tax");
	const $summaryLandedCost = $("#summary_landed_cost");
	const $summaryTotal = $("#summary_total");
	$summarySubtotal.text(`${subtotal.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);
	$summaryTax.text(`${taxAmount.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);
	$summaryLandedCost.text(`${landedTotal.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);
	$summaryTotal.text(`${total.toFixed(2)} ${TENANT_CURRENCY_SYMBOL}`);
}

// =====================================

// تحديث أسعار التكلفة عند تغيير العملة

// =====================================

function updateLineCosts() {
	const currency = $("#currency").val();

	const rate = parseFloat($("#exchange_rate").val()) || 1;

	$(".line-cost").each(function () {
		const baseCost = parseFloat($(this).data("base-cost"));

		if (!Number.isNaN(baseCost)) {
			let finalCost = baseCost;

			if (currency !== TENANT_BASE_CURRENCY && rate > 0) {
				finalCost = baseCost / rate;
			}

			$(this).val(finalCost.toFixed(2));

			// Recalculate line total

			const lineId = $(this).data("line");

			calculateLineTotal(lineId);
		}
	});

	void calculateTotals();
}

// =====================================

// تغيير العملة - جلب سعر الصرف

// =====================================

const $currency = $("#currency");
const $exchangeRate = $("#exchange_rate");

$currency.on("change", function () {
	const currency = $(this).val();

	if (currency !== TENANT_BASE_CURRENCY) {
		$.ajax({
			url: `/api/currency-rate/${currency}/${TENANT_BASE_CURRENCY}`,

			success: (data) => {
				const payload = data && data.data ? data.data : data;
				if (payload && payload.rate) {
					$exchangeRate.val(Number(payload.rate).toFixed(6));

					updateLineCosts();
				} else {
					notify("warning", "يرجى إدخال سعر الصرف يدوياً");
				}
			},

			error: () => {
				notify("warning", "يرجى إدخال سعر الصرف يدوياً");
			},
		});
	} else {
		$exchangeRate.val("1.000000");

		updateLineCosts();
	}
});

$exchangeRate.on("input change", () => {
	updateLineCosts();
});

// =====================================

// اختيار المورد - تعبئة البيانات

// =====================================

$("#supplier_id").on("change", function () {
	const selectedData = $(this).select2("data")[0];

	if (selectedData) {
		$("#supplier_phone").val(selectedData.phone || "");

		$("#supplier_email").val(selectedData.email || "");

		// عرض معلومات المورد

		if (selectedData.is_verified) {
			notify("success", `✅ مورد موثوق: ${selectedData.name}`);
		}
	}
});

// =====================================

// Event Delegation - للتعامل مع العناصر المضافة ديناميكياً

// =====================================

$(document).on("input change keyup", ".line-quantity, .line-cost, .line-discount", function () {
	const lineNumber = $(this).data("line");

	if (lineNumber === undefined) {
		return;
	}

	// Track the base-currency cost as costs are typed so updateLineCosts()
	// can re-derive values when the exchange rate changes.
	if ($(this).hasClass("line-cost")) {
		const enteredCost = parseFloat($(this).val()) || 0;

		const rate = parseFloat($("#exchange_rate").val()) || 1;

		const currency = $("#currency").val();

		$(this).data(
			"base-cost",
			currency !== TENANT_BASE_CURRENCY && rate > 0 ? enteredCost * rate : enteredCost,
		);
	}

	calculateLineTotal(lineNumber);

	void calculateTotals();
});

// =====================================

// التهيئة عند تحميل الصفحة

// =====================================

$(document).ready(() => {
	// إضافة أول سطر

	addLine();

	// حساب عند تغيير الضريبة

	$("#tax_rate").on("input change", () => {
		void calculateTotals();
	});

	// زر إعادة الحساب اليدوي

	$("#recalcTotalsBtn").on("click", () => {
		void calculateTotals();
	});

	// زر إضافة سطر منتج

	$("#addLineBtn").on("click", () => {
		addLine();
	});

	// التحقق قبل الإرسال

	$("#purchaseForm").on("submit", (e) => {
		const $productLines = $(".product-line");
		const lineCount = $productLines.length;

		if (lineCount === 0) {
			e.preventDefault();

			notify("error", "يجب إضافة منتج واحد على الأقل");

			return false;
		}

		// التحقق من اختيار المورد

		if (!$("#supplier_id").val()) {
			e.preventDefault();

			notify("error", "يجب اختيار المورد");

			return false;
		}

		// طباعة جميع البيانات قبل الإرسال

		// طباعة بيانات كل سطر

		$productLines.each(function (_index) {
			const lineId = $(this).attr("id");

			const lineNumber = lineId.split("_")[1];

			const _productId = $(`.line-product[data-line="${lineNumber}"]`).val();

			const _quantity = $(`.line-quantity[data-line="${lineNumber}"]`).val();

			const _cost = $(`.line-cost[data-line="${lineNumber}"]`).val();

			const _discount = $(`.line-discount[data-line="${lineNumber}"]`).val();
		});
	});
});
