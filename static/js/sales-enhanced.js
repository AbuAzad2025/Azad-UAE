/**
 * Sales Module - Enhanced Features
 * تحسينات خاصة بالمبيعات
 */

/* salesLineIndex scoped per file to avoid cross-page collision with purchases - idempotent for double-load safety */
var salesLineIndex = window.salesLineIndex || 0;
window.salesLineIndex = salesLineIndex;

let _isSubmitting = false;

// Two totals engines used to run on the create/edit form: this file's server
// preview and sales.js's local recalc. The local one overwrote the server's
// result on every keystroke. sales.js checks this marker and stays out of the
// way on the pages where the server preview owns the totals.
window._SERVER_TOTALS_AUTHORITATIVE = true;

// Direction/language come from the rendered document, not a hardcoded ar/rtl,
// so an English-locale tenant gets an English placeholder and an LTR picker.
const _docLang = document.documentElement.lang || "ar";
const _docDir = document.documentElement.dir || (_docLang.startsWith("ar") ? "rtl" : "ltr");
const _isRtl = _docDir === "rtl";

function getCsrfToken() {
	const meta = document.querySelector('meta[name="csrf-token"]');
	return meta ? meta.getAttribute("content") : "";
}

// ai-sales.js reads/writes #unit_price_<n> while this file owns #price_<n>.
// Mirroring the value keeps both selectors describing the same input.
function _syncPriceAlias(index) {
	const real = document.getElementById(`price_${index}`);
	const alias = document.getElementById(`unit_price_${index}`);
	if (real && alias) alias.value = real.value;
}

function _fmtRate(value) {
	const numeric = Number(value);
	return Number.isFinite(numeric) ? numeric.toFixed(6) : String(value);
}

/**
 * Add Product Line
 */
function addLine() {
	const html = `
        <div class="product-line mb-3 p-3" id="line_${salesLineIndex}" style="background: #f8f9fa; border-radius: 8px; border-right: 4px solid #667eea;">
            <div class="row">
                <div class="col-12 col-md-5">
                    <label class="font-weight-bold mb-1" for="product_${salesLineIndex}">
                        <i class="fas fa-box text-primary"></i> المنتج
                        <span class="text-danger">*</span>
                    </label>
                    <select name="lines[${salesLineIndex}][product_id]" id="product_${salesLineIndex}" class="form-control product-select" required
                            data-index="${salesLineIndex}" data-line-index="${salesLineIndex}" data-sales-product>
                        <option value="">بلا</option>
                    </select>
                    <small class="text-muted">ابحث بالاسم أو رقم القطعة</small>
                </div>
                <div class="col-6 col-md-2">
                    <label class="font-weight-bold mb-1" for="qty_${salesLineIndex}">
                        <i class="fas fa-sort-numeric-up text-info"></i> الكمية
                        <span class="text-danger">*</span>
                    </label>
                    <input type="number" name="lines[${salesLineIndex}][quantity]" id="qty_${salesLineIndex}" class="form-control quantity-input"
                           placeholder="الكمية" value="1" step="0.01" min="0.01" required
                           data-index="${salesLineIndex}" data-line-index="${salesLineIndex}" data-sales-recalc>
                    <small class="text-muted">عدد الوحدات</small>
                </div>
                <div class="col-6 col-md-2">
                    <label class="font-weight-bold mb-1" for="price_${salesLineIndex}">
                        <i class="fas fa-money-bill text-success"></i> السعر
                        <span class="text-danger">*</span>
                    </label>
                    <input type="number" name="lines[${salesLineIndex}][unit_price]" class="form-control price-input"
                           placeholder="السعر" step="0.01" min="0" required
                           id="price_${salesLineIndex}" data-index="${salesLineIndex}" data-sales-recalc
                           title="سعر الوحدة بالعملة الأساسية">
                    ${
											/* ai-sales.js binds #unit_price_<n>; keep a valued alias in sync so both
                          scripts write the same price without either owning the DOM. */ ""
										}
                    <input type="hidden" id="unit_price_${salesLineIndex}" data-price-alias-for="${salesLineIndex}" aria-hidden="true">
                    <small class="text-muted">${window._CURRENCY_SYMBOL || "₪"}/وحدة</small>
                </div>
                <div class="col-6 col-md-2">
                    <label class="font-weight-bold mb-1" for="discount_${salesLineIndex}">
                        <i class="fas fa-percent text-warning"></i> خصم
                    </label>
                    <input type="number" name="lines[${salesLineIndex}][discount_percent]" id="discount_${salesLineIndex}" class="form-control discount-input"
                           placeholder="خصم%" value="0" step="0.01" min="0" max="100"
                           data-sales-recalc>
                    <small class="text-muted">نسبة الخصم %</small>
                </div>
                <div class="col-6 col-md-2 text-center" id="serial_btn_container_${salesLineIndex}" style="display:none;">
                    <label class="font-weight-bold mb-1" for="serial_btn_${salesLineIndex}">&nbsp;</label>
                    <button type="button" class="btn btn-warning btn-sm btn-block" id="serial_btn_${salesLineIndex}"
                            data-sales-serial data-index="${salesLineIndex}">
                        <i class="fas fa-fingerprint"></i> سيريال
                    </button>
                    <small class="text-muted">مطلوب إدخال السيريال</small>
                </div>
                <div class="col-6 col-md-1">
                    <label class="font-weight-bold mb-1">&nbsp;</label>
                    <button type="button" class="btn btn-danger btn-sm btn-block" data-sales-remove data-index="${salesLineIndex}" title="حذف الصنف">
                        <i class="fas fa-trash"></i>
                    </button>
                </div>
            </div>
            <div class="row mt-2" id="line_info_${salesLineIndex}" style="display:none;">
                <div class="col-12">
                    <small class="text-muted">
                        <i class="fas fa-box mr-1"></i>المخزون: <span id="stock_${salesLineIndex}">-</span> |
                        <i class="fas fa-dollar-sign mr-1"></i>التكلفة: <span id="cost_${salesLineIndex}">-</span>
                    </small>
                </div>
            </div>
            <div class="row mt-2">
                <div class="col-12">
                    ${/* ai-sales.js renders its stock alert and market comparison here. */ ""}
                    <div id="stock_alert_${salesLineIndex}" class="ai-stock-alert"></div>
                    <div id="market_info_${salesLineIndex}" class="ai-market-info"></div>
                </div>
            </div>
            <div class="row mt-2">
                <div class="col-12 col-md-3">
                    <label class="font-weight-bold mb-1" for="warranty_start_${salesLineIndex}">
                        <i class="fas fa-shield-alt text-success"></i> بداية الضمان
                        <small class="text-muted">(اختياري)</small>
                    </label>
                    <input type="date" name="lines[${salesLineIndex}][warranty_start_date]" id="warranty_start_${salesLineIndex}" class="form-control form-control-sm"
                           title="يبقى فارغاً للاشتقاق التلقائي من مدة ضمان المنتج">
                </div>
                <div class="col-12 col-md-3">
                    <label class="font-weight-bold mb-1" for="warranty_end_${salesLineIndex}">
                        <i class="fas fa-calendar-times text-danger"></i> نهاية الضمان
                        <small class="text-muted">(اختياري)</small>
                    </label>
                    <input type="date" name="lines[${salesLineIndex}][warranty_end_date]" id="warranty_end_${salesLineIndex}" class="form-control form-control-sm"
                           title="يبقى فارغاً للاشتقاق التلقائي من مدة ضمان المنتج">
                </div>
            </div>
        </div>
    `;

	$("#linesContainer").append(html);

	const newSelect = $(`select[name="lines[${salesLineIndex}][product_id]"]`);

	// استخدام الفلتر الذكي الموحد
	if (window.SmartSelectors) {
		window.SmartSelectors.initProducts(newSelect[0]);
	} else {
		// Fallback: استخدام API موحد
		try {
			newSelect.select2({
				ajax: {
					url: window._API_SEARCH_URL || "/api/search",
					dataType: "json",
					delay: 250,
					data: (params) => ({
						q: params.term || "",
						type: "products",
						page: params.page || 1,
					}),
					processResults: (data) => ({
						results: (data.results || []).map((p) => ({
							id: p.id,
							text: p.name || p.text,
							price: p.default_price || p.regular_price || p.unit_price || 0,
							stock: p.current_stock || 0,
							cost: p.cost_price || 0,
							unit: p.unit || "قطعة",
							sku: p.sku,
						})),
						pagination: { more: data.has_more || false },
					}),
				},
				language: _docLang,
				dir: _docDir,
				placeholder: _isRtl ? "ابحث عن منتج..." : "Search product...",
				minimumInputLength: 0,
				width: "100%",
			});
		} catch (_e) {
			/* select2 not available - fallback already attempted */
		}
	}

	newSelect.on("select2:select", function (e) {
		// تحميل السعر والمخزون عند اختيار منتج
		const selectedData = e.params.data;
		const currentIndex = $(this).data("index");
		const customerId = $("#customer_id").val();

		// Load price based on customer type
		if (customerId && selectedData.id) {
			$.ajax({
				url: "/sales/api/get-price",
				data: {
					product_id: selectedData.id,
					customer_id: customerId,
					// The endpoint checks branch access on the chosen warehouse;
					// omitting it makes every price/stock lookup answer 403.
					warehouse_id: $("#warehouse_id").val(),
				},
				success: (response) => {
					const data = response?.data ? response.data : response;
					if (data.price) {
						_applyBasePrice(currentIndex, data.price);
					}
					if (data.current_stock !== undefined) {
						$(`#stock_${currentIndex}`).text(`${data.current_stock} ${data.unit || ""}`);
						$(`#line_info_${currentIndex}`).show();

						if (data.current_stock < 1) {
							$(`#stock_${currentIndex}`).addClass("text-danger font-weight-bold");
							if (typeof azad !== "undefined") {
								azad.showWarning("⚠️ تنبيه: المخزون منخفض للمنتج");
							}
						}
					}
					if (data.cost_price) {
						$(`#cost_${currentIndex}`).text(
							`${parseFloat(data.cost_price).toFixed(2)} ${window._CURRENCY_SYMBOL || "₪"}`,
						);
					}
					void calculateTotals();
				},
				error: () => {
					// Fallback to selected data
					if (selectedData.price) {
						_applyBasePrice(currentIndex, selectedData.price);
					}
					void calculateTotals();
				},
			});
		} else {
			// Use default price from search result
			if (selectedData.price) {
				_applyBasePrice(currentIndex, selectedData.price);
			}
		}

		if (selectedData.stock !== undefined) {
			$(`#stock_${currentIndex}`).text(`${selectedData.stock} ${selectedData.unit || ""}`);
			$(`#line_info_${currentIndex}`).show();
		}

		if (selectedData.cost) {
			$(`#cost_${currentIndex}`).text(
				`${parseFloat(selectedData.cost).toFixed(2)} ${window._CURRENCY_SYMBOL || "₪"}`,
			);
		}

		// حساب الإجماليات
		void calculateTotals();
	});

	salesLineIndex++;
	$("#line_count").val(salesLineIndex);
}

/**
 * Store a base-currency price on a line and render it converted to the
 * currently selected currency. Keeps `data("base-price")` in sync so
 * updateLinePrices() can re-derive prices when the exchange rate changes.
 */
function _applyBasePrice(index, basePrice) {
	const numericBase = parseFloat(basePrice);
	if (!Number.isFinite(numericBase)) return;
	const $priceInput = $(`#price_${index}`);
	$priceInput.data("base-price", numericBase);
	const rate = parseFloat($("#exchange_rate").val()) || 1;
	const currency = $("#currency").val();
	let finalPrice = numericBase;
	if (currency !== (window._FX_FALLBACK_BASE || "ILS") && rate > 0) {
		finalPrice = numericBase / rate;
	}
	$priceInput.val(finalPrice.toFixed(2));
	_syncPriceAlias(index);
}

/**
 * Remove Product Line
 */
function _removeLine(index) {
	const $line = $(`#line_${index}`);
	if (!$line.length) return;
	// Keep a nameless placeholder at this DOM position. ai-sales.js rechecks
	// prices on customer change with a positional .each() loop; dropping the
	// node shifts later lines down and sends their recommendations to the
	// wrong #unit_price_<n>. The placeholder has no name, so it is never
	// submitted, priced or autosaved.
	$line
		.empty()
		.removeClass("product-line")
		.addClass("d-none")
		.attr("id", `line_${index}_removed`)
		.append(
			$('<select class="product-select" disabled tabindex="-1" aria-hidden="true"></select>'),
		);
	_serialStore.delete(index);
	if (_serialModalLine === index) _serialModalLine = null;
	void calculateTotals();
}

/**
 * Load Product Price based on Customer Type
 */
function _loadProductPrice(index) {
	const customerId = $("#customer_id").val();
	const productId = $(`select[name="lines[${index}][product_id]"]`).val();

	if (!customerId || !productId) {
		return;
	}

	azad.showLoading();

	$.ajax({
		url: "/sales/api/get-price",
		data: {
			product_id: productId,
			customer_id: customerId,
			warehouse_id: $("#warehouse_id").val(),
		},
		success: (response) => {
			const data = response?.data ? response.data : response;
			// Store base price in base currency
			$(`#price_${index}`).data("base-price", data.price);

			// Calculate price based on current currency
			const rate = parseFloat($("#exchange_rate").val()) || 1;
			const currency = $("#currency").val();

			let finalPrice = data.price;
			if (currency !== (window._FX_FALLBACK_BASE || "ILS") && rate > 0) {
				finalPrice = data.price / rate;
			}

			$(`#price_${index}`).val(finalPrice.toFixed(2));
			_syncPriceAlias(index);

			if (data.current_stock !== undefined) {
				$(`#stock_${index}`).text(`${data.current_stock} ${data.unit || ""}`);

				if (data.current_stock < 1) {
					$(`#stock_${index}`).addClass("text-danger font-weight-bold");
					azad.showError(`⚠️ تنبيه: المخزون منخفض للمنتج`);
				}
			}

			if (data.cost_price && data.cost_price > 0) {
				$(`#cost_${index}`).text(`${data.cost_price.toFixed(2)} ${window._CURRENCY_SYMBOL || "₪"}`);
			}

			// Check Serial Number Requirement (Outside cost check, always check product data)
			if (data.has_serial_number) {
				$(`#serial_btn_container_${index}`).show();
				$(`#serial_btn_${index}`).data("product-name", data.name);
				$(`#serial_btn_${index}`).data("needed", true);

				// Adjust column width to fit button
				$(`#serial_btn_container_${index}`).prev().removeClass("col-md-2").addClass("col-md-1"); // Discount
				// $(`#serial_btn_container_${index}`).prev().prev().removeClass('col-md-2').addClass('col-md-2'); // Price
			} else {
				$(`#serial_btn_container_${index}`).hide();
				$(`#serial_btn_${index}`).data("needed", false);
				$(`#serial_btn_container_${index}`).prev().removeClass("col-md-1").addClass("col-md-2"); // Restore Discount
			}

			$(`#line_info_${index}`).show();

			void calculateTotals();
			azad.hideLoading();
		},
		error: () => {
			azad.hideLoading();
			azad.showError("فشل تحميل السعر");
		},
	});
}

/**
 * Serial Number Entry (P2 fix)
 * Serial-required products collect their numbers in the #serialNumberModal
 * present on sales/create.html and write them back as hidden
 * lines[i][serials][] fields consumed by routes/sales.py. Previously this
 * feature was dead code: openSerialModal was referenced but never defined.
 */
const _serialStore = new Map();
let _serialModalLine = null;

function _serialQtyNeeded(lineIndex) {
	return parseInt($(`input[name="lines[${lineIndex}][quantity]"]`).val() || "0", 10) || 0;
}

function _serialHiddenInputs(lineIndex) {
	return $(`#line_${lineIndex}`).find(`input[name="lines[${lineIndex}][serials][]"]`);
}

function _serialSyncFromHidden(lineIndex) {
	const existing = [];
	_serialHiddenInputs(lineIndex).each(function () {
		const value = $(this).val().trim();
		if (value) existing.push(value);
	});
	_serialStore.set(lineIndex, existing);
}

function _serialRenderList() {
	// Every caller sets _serialModalLine before rendering (or guards it
	// itself), so the old null check could only be hit from a broken caller.
	const serials = _serialStore.get(_serialModalLine) || [];
	const list = $("#serial_list");
	list.empty();
	serials.forEach((sn) => {
		const removeBtn = $("<button></button>")
			.attr("type", "button")
			.addClass("btn btn-sm btn-link text-danger")
			.text("×")
			.on("click", () => _serialRemove(sn));
		list.append(
			$("<li></li>")
				.addClass("list-group-item d-flex justify-content-between align-items-center")
				.append($("<span></span>").text(sn))
				.append(removeBtn),
		);
	});
	$("#serial_count").text(serials.length);
	const needed = _serialQtyNeeded(_serialModalLine);
	$("#save_serials_btn").prop("disabled", needed === 0 || serials.length !== needed);
	$("#serial_input").val("").focus();
}

function _serialAdd() {
	if (_serialModalLine === null) return;
	const input = $("#serial_input");
	const value = input.val().trim();
	if (!value) return;
	const serials = _serialStore.get(_serialModalLine) || [];
	if (serials.includes(value)) {
		azad.showError("⚠️ هذا الرقم التسلسلي مُدخل مسبقاً");
		return;
	}
	serials.push(value);
	_serialStore.set(_serialModalLine, serials);
	_serialRenderList();
}

function _serialGenerate() {
	if (_serialModalLine === null) return;
	const serials = _serialStore.get(_serialModalLine) || [];
	const needed = _serialQtyNeeded(_serialModalLine);
	let attempts = 0;
	while (serials.length < needed && attempts < needed * 10) {
		attempts++;
		const datePart = new Date().toISOString().slice(0, 10).replace(/-/g, "");
		const randomPart = Math.random().toString(36).substring(2, 6).toUpperCase();
		const candidate = `${datePart}-${randomPart}`;
		if (!serials.includes(candidate)) serials.push(candidate);
	}
	_serialStore.set(_serialModalLine, serials);
	_serialRenderList();
}

function _serialRemove(sn) {
	if (_serialModalLine === null) return;
	_serialStore.set(
		_serialModalLine,
		(_serialStore.get(_serialModalLine) || []).filter((s) => s !== sn),
	);
	_serialRenderList();
}

function _serialPrint() {
	if (_serialModalLine === null) return;
	const serials = _serialStore.get(_serialModalLine) || [];
	if (serials.length === 0) return;
	const printWindow = window.open("", "_blank", "width=400,height=600");
	printWindow.document.open();
	printWindow.document.write("<html><head><title>طباعة الأرقام التسلسلية</title>");
	printWindow.document.write(
		"<style>body{font-family:Arial;padding:20px}.serial{border:1px solid #000;padding:8px;margin:4px 0;text-align:center;font-size:18px;letter-spacing:2px}</style>",
	);
	printWindow.document.write("</head><body>");
	printWindow.document.write('<h2 style="text-align:center">الأرقام التسلسلية</h2>');
	serials.forEach((s) => {
		const safe = String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
		printWindow.document.write(`<div class="serial">${safe}</div>`);
	});
	printWindow.document.write("</body></html>");
	printWindow.document.close();
	printWindow.print();
}

function _serialSave() {
	if (_serialModalLine === null) return;
	const lineIndex = _serialModalLine;
	const serials = _serialStore.get(lineIndex) || [];
	_serialHiddenInputs(lineIndex).remove();
	const container = $(`#line_${lineIndex}`);
	serials.forEach((sn) => {
		container.append(
			$('<input type="hidden">').attr("name", `lines[${lineIndex}][serials][]`).val(sn),
		);
	});
	$("#serialNumberModal").modal("hide");
}

/**
 * Trigger Serial Modal
 */
function _triggerSerialModal(salesLineIndex) {
	const btn = $(`#serial_btn_${salesLineIndex}`);
	if (!btn.data("needed")) return;

	const productName = btn.data("product-name");
	_serialModalLine = salesLineIndex;
	_serialSyncFromHidden(salesLineIndex);
	$("#serial_product_name").text(productName || "");
	$("#serial_quantity_needed").text(String(_serialQtyNeeded(salesLineIndex)));
	_serialRenderList();
	$("#serialNumberModal").modal("show");
}

/**
 * Update all line prices based on exchange rate
 */
function updateLinePrices() {
	const $exchangeRate = $("#exchange_rate");
	const $currency = $("#currency");
	const rate = parseFloat($exchangeRate.val()) || 1;
	const currency = $currency.val();

	$(".product-line").each(function () {
		const index = $(this).find(".product-select").data("index");
		const $priceInput = $(`#price_${index}`);
		const basePrice = parseFloat($priceInput.data("base-price"));

		if (!Number.isNaN(basePrice)) {
			let finalPrice = basePrice;
			if (currency !== (window._FX_FALLBACK_BASE || "ILS") && rate > 0) {
				finalPrice = basePrice / rate;
			}
			$priceInput.val(finalPrice.toFixed(2));
		}
		_syncPriceAlias(index);
	});

	updateCurrencyLabels();
	void calculateTotals();
}

function updateCurrencyLabels() {
	const $currency = $("#currency");
	const currency = $currency.val();
	$("#discount_currency").text(currency);
	$("#shipping_currency").text(currency);
	$("#shipping_currency_inline").text(currency);
	$("#total_currency_label").text(currency);
}

/**
 * Calculate All Totals
 */
// حساب الإجماليات - Backend Calculation
let _totalsServerDown = false;

// Warn once per outage episode instead of spamming a toast on every keystroke.
function _clientSideFallback() {
	if (!_totalsServerDown) {
		_totalsServerDown = true;
		azad.showWarning(
			"⚠️ تعذر الاتصال بالخادم — تم حساب الإجماليات محلياً وقد تختلف عن الحساب الرسمي",
		);
	}
	return calculateTotalsClientSide();
}

// The preview must use the same inputs as the posted invoice: the server
// derives each line's tax category from product_id, honours the tenant's
// prices_include_vat setting, and treats a blank rate as "unspecified".
// Only the newest keystroke matters, so supersede the previous request.
let _totalsAbort = null;
let _totalsTimer = null;

function scheduleCalculateTotals() {
	// Coalesce events in the same tick; AbortController drops any superseded
	// in-flight request, which is where the real request suppression happens.
	clearTimeout(_totalsTimer);
	_totalsTimer = setTimeout(() => void calculateTotals(), 0);
}

async function calculateTotals() {
	try {
		const lines = [];
		$('[name^="lines"][name$="[quantity]"]').each(function () {
			const $line = $(this).closest(".product-line");
			const productValue = $line.find('[name$="[product_id]"]').val();
			const qty = parseFloat($(this).val()) || 0;
			const price = parseFloat($line.find('[name$="[unit_price]"]').val()) || 0;
			const discount = parseFloat($line.find('[name$="[discount_percent]"]').val()) || 0;

			if (qty > 0 || price > 0) {
				const line = {
					quantity: qty,
					unit_price: price,
					discount_percent: discount,
				};
				// Only send a product when the picker actually selected one, so
				// manual lines keep the historical payload shape.
				if (productValue) line.product_id = Number(productValue);
				lines.push(line);
			}
		});

		const discount_amount = parseFloat($('[name="discount_amount"]').val()) || 0;
		const shipping_cost = parseFloat($('[name="shipping_cost"]').val()) || 0;
		const rawTax = $('[name="tax_rate"]').val();
		// Blank means "let the server pick the statutory/default rate"; sending
		// 0 here used to suppress VAT in the preview but not on the invoice.
		const tax_rate =
			rawTax === "" || rawTax === null || rawTax === undefined ? null : parseFloat(rawTax) || 0;
		const prices_include_vat =
			$("#prices_include_vat").val() === "true" || $("#prices_include_vat").is(":checked");

		if (_totalsAbort) _totalsAbort.abort();
		_totalsAbort = new AbortController();

		const response = await fetch("/sales/api/calculate-totals", {
			method: "POST",
			headers: {
				"Content-Type": "application/json",
				"X-CSRFToken": getCsrfToken(),
			},
			credentials: "same-origin",
			signal: _totalsAbort.signal,
			body: JSON.stringify({
				lines: lines,
				discount_amount: discount_amount,
				shipping_cost: shipping_cost,
				tax_rate: tax_rate,
				prices_include_vat: prices_include_vat,
			}),
		});

		const responseJson = await response.json();
		const result = responseJson?.data ? responseJson.data : responseJson;

		if (responseJson.success) {
			_totalsServerDown = false;
			const fmt = (value) => azad.formatNumber(Number(value) || 0);
			$("#subtotal").text(fmt(result.subtotal));
			$("#total").text(fmt(result.total));
			$("#line_count_display").text(result.line_count);
			// The posted invoice shows the full breakdown; so must the preview.
			$("#preview_discount").text(fmt(result.discount));
			$("#preview_promotion").text(fmt(result.promotion_discount));
			$("#preview_shipping").text(fmt(result.shipping));
			$("#preview_tax").text(fmt(result.tax_amount));

			return {
				subtotal: result.subtotal,
				discount: result.discount,
				shipping: result.shipping,
				tax: result.tax_amount,
				total: result.total,
				lineCount: result.line_count,
			};
		}
		return _clientSideFallback();
	} catch (error) {
		if (error?.name === "AbortError") {
			// A newer keystroke already replaced this request.
			return { subtotal: 0, discount: 0, shipping: 0, tax: 0, total: 0, lineCount: 0 };
		}
		return _clientSideFallback();
	}
}

// Fallback: حساب محلي في حالة فشل الـ backend
function calculateTotalsClientSide() {
	let subtotal = 0;
	let lineCount = 0;

	$('[name^="lines"][name$="[quantity]"]').each(function () {
		const qty = parseFloat($(this).val()) || 0;
		const price =
			parseFloat($(this).closest(".product-line").find('[name$="[unit_price]"]').val()) || 0;
		const discount =
			parseFloat($(this).closest(".product-line").find('[name$="[discount_percent]"]').val()) || 0;

		if (qty > 0 && price > 0) {
			const lineTotal = qty * price * (1 - discount / 100);
			subtotal += lineTotal;
			lineCount++;
		}
	});

	const discount = parseFloat($('[name="discount_amount"]').val()) || 0;
	const shipping = parseFloat($('[name="shipping_cost"]').val()) || 0;
	const taxRate = parseFloat($('[name="tax_rate"]').val()) || 0;

	const afterDiscount = subtotal - discount + shipping;
	const tax = afterDiscount * (taxRate / 100);
	const total = afterDiscount + tax;

	$("#subtotal").text(azad.formatNumber(subtotal));
	$("#total").text(azad.formatNumber(total));
	$("#line_count_display").text(lineCount);
	$("#preview_discount").text(azad.formatNumber(discount));
	$("#preview_promotion").text("0.00");
	$("#preview_shipping").text(azad.formatNumber(shipping));
	$("#preview_tax").text(azad.formatNumber(tax));

	return {
		subtotal: subtotal,
		discount: discount,
		shipping: shipping,
		tax: tax,
		total: total,
		lineCount: lineCount,
	};
}

/**
 * Load Exchange Rate when Currency Changes
 * Allows manual editing with audit trail
 */
let serverExchangeRate = null; // Store server rate for comparison
let _lastFxValue = null; // Last rate that actually went through repricing + audit

$("#currency").on("change", function () {
	const currency = $(this).val();
	const $rateInput = $("#exchange_rate");

	// Update payment currency display
	$("#payment_currency_display").text(currency);

	if (currency === (window._FX_FALLBACK_BASE || "ILS")) {
		$rateInput.val("1.000000");
		$rateInput.data("server-rate", 1);
		serverExchangeRate = 1;
		$rateInput.prop("readonly", false);
		$rateInput.css("background-color", "#e9ecef");
		azad.showInfo(
			`💡 العملة: ${window._CURRENCY_NAME_AR || "درهم"} - الأسعار والمدفوع بالـ${window._CURRENCY_NAME_AR || "درهم"}`,
		);
		// Repricing must happen even on the base-currency path: ai-sales.js
		// writes #exchange_rate without emitting a change event.
		_fxRepriceAndAudit();
		return;
	}

	$rateInput.val("...").css("background-color", "#fff8dc");

	$.ajax({
		url: `/api/currency-rate/${currency}/${window._FX_FALLBACK_BASE || "ILS"}`,
		success: (data) => {
			const payload = data && data.data ? data.data : data;
			if (payload && payload.rate) {
				serverExchangeRate = payload.rate;
				$rateInput.val(Number(payload.rate).toFixed(6));
				$rateInput.data("server-rate", payload.rate);
				$rateInput.prop("readonly", false);
				$rateInput.css("background-color", "#d4edda");
				azad.showSuccess(
					`✅ تم جلب سعر الصرف: 1 ${currency} = ${Number(payload.rate).toFixed(3)} ${window._FX_FALLBACK_BASE || "ILS"}`,
				);
				_fxRepriceAndAudit();
			} else if (payload && payload.manual_input_required) {
				serverExchangeRate = null;
				_lastFxValue = null;
				$rateInput.val("");
				$rateInput.prop("readonly", false);
				$rateInput.css("background-color", "#fff3cd");
				$rateInput.focus();
				azad.showError("⚠️ يرجى إدخال سعر الصرف يدوياً");
			}
		},
		error: () => {
			serverExchangeRate = null;
			_lastFxValue = null;
			$rateInput.val("");
			$rateInput.prop("readonly", false);
			$rateInput.css("background-color", "#f8d7da");
			azad.showError("⚠️ فشل تحميل سعر الصرف - يرجى الإدخال يدوياً");
		},
	});
});

/**
 * The single authoritative exchange-rate path.
 *
 * ai-sales.js also suggests a rate and writes #exchange_rate with .val(),
 * which emits no change/input event and used to leave the line prices and the
 * audit fields stale. Every way the value can change — explicit change/input,
 * a custom event from another module, the currency fetch above, or a silent
 * programmatic write caught by the poll below — funnels through here, so no
 * rate write escapes repricing.
 */
function _fxRepriceAndAudit() {
	if (typeof $ !== "function") return;
	const $input = $("#exchange_rate");
	if (!$input.length) return;
	const raw = $input.val();
	if (raw === _lastFxValue) return;
	_lastFxValue = raw;
	const manualRate = parseFloat(raw);
	const serverRate = parseFloat($input.data("server-rate")) || serverExchangeRate;

	if (!manualRate || manualRate <= 0) {
		azad.showError("⚠️ سعر الصرف يجب أن يكون أكبر من صفر");
		if (serverRate) {
			$input.val(_fmtRate(serverRate));
		}
		return;
	}

	if (serverRate && manualRate !== serverRate) {
		const diff = (((manualRate - serverRate) / serverRate) * 100).toFixed(2);
		const diffText = diff > 0 ? `+${diff}%` : `${diff}%`;

		if (manualRate < serverRate) {
			// Manual rate is lower than server rate - requires documentation
			$input.css("background-color", "#f8d7da");
			azad.showWarning(
				`⚠️ تحذير: سعر الصرف المدخل (${manualRate.toFixed(6)}) أقل من سعر السيرفر (${_fmtRate(serverRate)}) بنسبة ${diffText}` +
					`\nسيتم توثيق هذا التغيير في سجل العمليات`,
			);

			// Add hidden field to track manual override
			const $saleForm = $("#saleForm");
			$saleForm.find('input[name="exchange_rate_manual"]').remove();
			$saleForm.append(`
                <input type="hidden" name="exchange_rate_manual" value="true">
                <input type="hidden" name="exchange_rate_server" value="${serverRate}">
                <input type="hidden" name="exchange_rate_difference" value="${diff}">
            `);
		} else if (manualRate > serverRate) {
			$input.css("background-color", "#d1ecf1");
			azad.showInfo(`ℹ️ سعر الصرف المدخل أعلى من السيرفر بنسبة ${diffText}`);
		} else {
			$input.css("background-color", "#d4edda");
		}
	} else if (!serverRate) {
		// Manual input without server rate
		$input.css("background-color", "#fff3cd");
		const $saleForm = $("#saleForm");
		$saleForm.find('input[name="exchange_rate_manual"]').remove();
		$saleForm.append(`<input type="hidden" name="exchange_rate_manual" value="true">`);
	}

	// updateLinePrices() re-renders every line from its stored base price and
	// then asks the server for the authoritative totals.
	updateLinePrices();
}

// Explicit user edits and custom events from other rate providers.
$("#exchange_rate").on("change input", _fxRepriceAndAudit);
document.addEventListener("sales:exchange-rate-changed", _fxRepriceAndAudit);
document.addEventListener("ai:exchange-rate-changed", _fxRepriceAndAudit);

// A programmatic .val() write emits no DOM event, so observe the value as well
// as the element's value attribute. The attribute observer is cheap; the poll
// is what catches jQuery's .val() (which only changes the property).
$(document).ready(() => {
	if (typeof $ !== "function") return;
	const $input = $("#exchange_rate");
	if (!$input.length) return;
	if (window.MutationObserver) {
		new MutationObserver(() => _fxRepriceAndAudit()).observe($input[0], {
			attributes: true,
			attributeFilter: ["value"],
		});
	}
	if (window._salesFxPoll) clearInterval(window._salesFxPoll);
	window._salesFxPoll = setInterval(() => {
		if (typeof $ !== "function" || !document.getElementById("exchange_rate")) return;
		const value = parseFloat($input.val());
		// Placeholders ("...") and blank manual-input states are not rates.
		if (Number.isFinite(value) && value > 0) _fxRepriceAndAudit();
	}, 250);
});

/**
 * Handle Payment Method Change - Show Dynamic Fields
 */
$("#payment_method").on("change", function () {
	const method = $(this).val();
	const $container = $("#payment_fields_container");
	const $amountGroup = $("#payment_amount_group");

	// Clear previous fields
	$container.empty();

	if (!method) {
		// No payment method selected (deferred payment)
		$amountGroup.hide();
		return;
	}

	// Show payment amount field
	$amountGroup.show();

	// Load dynamic fields from API
	$.ajax({
		url: `/api/payment-fields/${method}`,
		success: (data) => {
			if (data.fields && data.fields.length > 0) {
				let html = '<hr class="my-3">';
				html += `<h6 class="mb-3">${data.ar_title || "تفاصيل الدفع"}</h6>`;

				data.fields.forEach((field) => {
					const label = field.label_ar || field.label || field.name;
					const required = field.required ? "required" : "";
					const requiredStar = field.required ? " *" : "";

					html += `
                        <div class="form-group">
                            <label class="font-weight-bold">${label}${requiredStar}</label>
                    `;

					if (field.type === "select" && field.options) {
						html += `<select name="${field.name}" class="form-control" ${required}>`;
						html += '<option value="">اختر...</option>';
						field.options.forEach((opt) => {
							html += `<option value="${opt.value}">${opt.label_ar || opt.label_en}</option>`;
						});
						html += "</select>";
					} else {
						html += `
                            <input 
                                type="${field.type || "text"}" 
                                name="${field.name}" 
                                class="form-control" 
                                ${required}
                                placeholder="${label}">
                        `;
					}

					html += "</div>";
				});

				$container.html(html);
			}
		},
		error: () => {
			azad.showError("⚠️ فشل تحميل حقول الدفع");
		},
	});
});

/**
 * Initialize on Document Ready
 */
$(document).ready(() => {
	// This script is loaded globally, but select2 is only included on the sale
	// create/edit pages. Calling .select2() on any other page (or on a page
	// where the plugin asset failed to load) throws and aborts the rest of the
	// ready handler. Guard both the element and the plugin.
	const $customer = $("#customer_id");
	if ($customer.length && typeof $.fn.select2 === "function") {
		$customer.select2({
			placeholder: _isRtl ? "ابحث عن زبون..." : "Search customer...",
			language: _docLang,
			dir: _docDir,
			width: "100%",
			ajax: {
				url: window._API_SEARCH_URL || "/api/search",
				dataType: "json",
				delay: 250,
				data: (params) => ({
					q: params.term,
					type: "customers",
					page: params.page || 1,
				}),
				processResults: (data) => {
					const payload = data?.data ?? data;
					return {
						results: payload?.results || [],
						pagination: { more: Boolean(payload?.has_more) },
					};
				},
				cache: true,
			},
			minimumInputLength: 0,
			templateResult: (customer) => {
				if (customer.loading) return customer.text;
				return $(`<span>${customer.text}</span>`);
			},
			templateSelection: (customer) => customer.text,
		});
	}

	addLine();

	$('[name="discount_amount"], [name="shipping_cost"], [name="tax_rate"]').on(
		"change keyup",
		scheduleCalculateTotals,
	);

	$("#saleForm").on("submit", async function (e) {
		e.preventDefault();
		if (_isSubmitting) return false;
		_isSubmitting = true;
		const submitBtn = this.querySelector('[type="submit"]');
		if (submitBtn) {
			submitBtn.disabled = true;
			submitBtn.classList.add("btn-loading");
		}
		const release = () => {
			_isSubmitting = false;
			if (submitBtn) {
				submitBtn.disabled = false;
				submitBtn.classList.remove("btn-loading");
			}
		};
		const totals = await calculateTotals();

		if (totals.lineCount === 0) {
			release();
			azad.showError("⚠️ يجب إضافة منتج واحد على الأقل");
			return false;
		}

		// Don't block if total is 0 - could be all free items
		if (totals.total < 0) {
			release();
			azad.showError("⚠️ الإجمالي لا يمكن أن يكون سالب");
			return false;
		}

		if (!$("#customer_id").val()) {
			release();
			azad.showError("⚠️ يجب اختيار زبون");
			return false;
		}

		azad.showLoading();
		// Native form.submit() does not dispatch a submit event, so the draft
		// utility's own submit listener never fires here. Keep a one-shot
		// snapshot for a rejected POST (the create template restores it when a
		// danger flash is present), then clear the live draft explicitly.
		if (window.DraftAutosave) {
			window.DraftAutosave.save("sales_create_pending", this);
			window.DraftAutosave.clear("sales_create");
		}
		this.submit();
	});

	$(document).on("click", '[data-action="add-line"]', () => {
		addLine();
	});

	// Wire the serial entry modal (template: sales/create.html).
	if (document.getElementById("serialNumberModal")) {
		$("#add_serial_btn").on("click", _serialAdd);
		$("#generate_serial_btn").on("click", _serialGenerate);
		$("#print_serials_btn").on("click", _serialPrint);
		$("#save_serials_btn").on("click", _serialSave);
	}
});

// Strict CSP blocks inline event-handler attributes in the markup generated by
// addLine(). Delegate the data-attributes to the file-private handlers instead.
document.addEventListener("change", (event) => {
	if (event.target.matches("[data-price-alias-for]")) {
		// ai-sales.js wrote #unit_price_<n> and triggered change: promote that
		// value into the real input this script owns, then reprice/recalculate.
		const index = Number(event.target.getAttribute("data-price-alias-for"));
		const $real = $(`#price_${index}`);
		$real.val(event.target.value);
		$real.trigger("change");
	} else if (event.target.matches("[data-sales-product]")) {
		_loadProductPrice(Number(event.target.getAttribute("data-index")));
	} else if (event.target.matches("[data-sales-recalc]")) {
		_syncPriceAlias(Number(event.target.getAttribute("data-index")) || 0);
		scheduleCalculateTotals();
	}
});
document.addEventListener("input", (event) => {
	if (event.target.matches("[data-sales-recalc]")) scheduleCalculateTotals();
});
document.addEventListener("click", (event) => {
	const target = event.target.closest("[data-sales-remove],[data-sales-serial]");
	if (!target) return;
	event.preventDefault();
	const index = Number(target.getAttribute("data-index"));
	if (target.hasAttribute("data-sales-remove")) _removeLine(index);
	else _triggerSerialModal(index);
});
window.loadProductPrice = _loadProductPrice;
window.triggerSerialModal = _triggerSerialModal;
window.removeLine = _removeLine;
