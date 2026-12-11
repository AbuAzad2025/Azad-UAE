// AI-Enhanced Sales Form
// Auto-pricing, stock alerts, and smart recommendations

$(document).ready(() => {
	function getCsrfToken() {
		return document.querySelector('meta[name="csrf-token"]')?.content || "";
	}

	// Escape untrusted server/AI-provided strings before injecting into HTML
	// (defense against stored-XSS / prompt-injection-to-XSS).
	// Delegated to the shared helper in window.AzadUtils (single source of truth).
	function esc(v) {
		if (window.AzadUtils && typeof window.AzadUtils.escapeHtml === "function") {
			return window.AzadUtils.escapeHtml(v);
		}
		return String(v == null ? "" : v)
			.replace(/&/g, "&amp;")
			.replace(/</g, "&lt;")
			.replace(/>/g, "&gt;")
			.replace(/"/g, "&quot;")
			.replace(/'/g, "&#39;");
	}

	// Server/AI numbers are untrusted: toFixed() on a string or null used to
	// throw and kill the whole sales form. Render a placeholder instead.
	function fmt(value, digits) {
		const n = Number(value);
		return Number.isFinite(n) ? n.toFixed(digits) : "—";
	}

	function aiErrorText(xhr) {
		const status = xhr && xhr.status;
		if (status === 403) return "لا تملك صلاحية لهذه الميزة — راجع صلاحياتك أو تواصل مع المدير";
		if (status === 408 || status === 504) return "انتهت مهلة الطلب — حاول مرة أخرى";
		if (status === 429) return "طلبات كثيرة جداً — انتظر قليلاً ثم حاول";
		if (status === 422) return "البيانات المرسلة غير صالحة — راجع الاختيارات";
		return "تعذر إكمال الطلب — حاول مرة أخرى";
	}

	function setBusy(elementId, busy) {
		const el = document.getElementById(elementId);
		if (!el) return;
		if (busy) el.setAttribute("aria-busy", "true");
		else el.removeAttribute("aria-busy");
	}

	function showAiAlert($target, kind, text) {
		$target.html(`<div class="alert alert-${kind} alert-sm mt-2" role="status">${esc(text)}</div>`);
	}

	function spinnerHtml(text) {
		return `<div class="alert alert-light alert-sm mt-2" role="status"><i class="fas fa-spinner fa-spin" aria-hidden="true"></i> ${esc(text)}</div>`;
	}

	// توصية السعر عند اختيار منتج وعميل
	function checkPriceRecommendation(productId, customerId, lineIndex) {
		if (!productId || !customerId) return;

		$.ajax({
			url: "/ai/recommend-price",
			method: "POST",
			contentType: "application/json",
			headers: { "X-CSRFToken": getCsrfToken() },
			data: JSON.stringify({
				product_id: productId,
				customer_id: customerId,
			}),
			beforeSend: () => {
				const priceInput = $(`#unit_price_${lineIndex}`);
				priceInput.parent().find(".ai-recommendation").remove();
				priceInput.after(
					`<span class="badge badge-light ai-recommendation" role="status" aria-busy="true"><i class="fas fa-spinner fa-spin" aria-hidden="true"></i> ${esc("جاري حساب التوصية...")}</span>`,
				);
				setBusy(`unit_price_${lineIndex}`, true);
			},
			success: (response) => {
				// ZERO FRONTEND PRICE CALC: recommended_price from backend API only
				// Client does NOT parse or compute price; only renders server response
				const priceInput = $(`#unit_price_${lineIndex}`);
				setBusy(`unit_price_${lineIndex}`, false);
				priceInput.parent().find(".ai-recommendation").remove();

				// ZERO FRONTEND PRICE CALC: rely solely on backend recommended_price
				if (response && Number(response.recommended_price) > 0) {
					// Display recommendation badge without client-side price comparison/computation
					// إظهار توصية — event delegation بدل onclick (متوافق مع nonce-CSP)
					const btnId = `aiApplyPrice_${lineIndex}`;
					const priceText = fmt(response.recommended_price, 2);
					const badge = `
                        <span class="badge badge-info ai-recommendation" style="margin-right: 5px;">
                            <i class="fas fa-robot" aria-hidden="true"></i> موصى به: ${esc(priceText)}
                            <button type="button" id="${btnId}" class="btn btn-xs btn-light ml-1" data-price="${esc(priceText)}">
                                تطبيق
                            </button>
                        </span>
                     `;

					priceInput.after(badge);
					document.getElementById(btnId)?.addEventListener("click", () => {
						// ZERO FRONTEND PRICE CALC: apply backend-recommended price directly
						const serverPrice =
							Number(document.getElementById(btnId)?.getAttribute("data-price")) || 0;
						window._applyRecommendedPrice(lineIndex, serverPrice);
					});
				}
			},
			error: (xhr) => {
				const priceInput = $(`#unit_price_${lineIndex}`);
				setBusy(`unit_price_${lineIndex}`, false);
				priceInput.parent().find(".ai-recommendation").remove();
				priceInput.after(
					`<span class="badge badge-warning ai-recommendation" role="status">${esc(aiErrorText(xhr))}</span>`,
				);
			},
		});
	}

	// فحص المخزون (callers guarantee productId/quantity — guarded at the change handler)
	function checkStockAlert(productId, quantity, lineIndex) {
		const alertId = `stock_alert_${lineIndex}`;
		$.ajax({
			url: "/ai/check-stock",
			method: "POST",
			contentType: "application/json",
			headers: { "X-CSRFToken": getCsrfToken() },
			data: JSON.stringify({
				product_id: productId,
				quantity: quantity,
			}),
			beforeSend: () => {
				setBusy(alertId, true);
				$(`#${alertId}`).html(spinnerHtml("جاري فحص المخزون..."));
			},
			success: (response) => {
				const alertContainer = $(`#${alertId}`);
				setBusy(alertId, false);
				alertContainer.empty();

				if (response && response.type === "error") {
					alertContainer.html(`
                        <div class="alert alert-danger alert-sm mt-2">
                            <i class="fas fa-exclamation-triangle" aria-hidden="true"></i> ${esc(response.message)}
                        </div>
                     `);
				} else if (response && response.type === "warning") {
					alertContainer.html(`
                        <div class="alert alert-warning alert-sm mt-2">
                            <i class="fas fa-exclamation-circle" aria-hidden="true"></i> ${esc(response.message)}
                        </div>
                     `);
				}
			},
			error: (xhr) => {
				setBusy(alertId, false);
				showAiAlert($(`#${alertId}`), "warning", aiErrorText(xhr));
			},
		});
	}

	// تحليل سلوك العميل
	function analyzeCustomer(customerId) {
		if (!customerId) return;

		$.ajax({
			url: `/ai/analyze-customer/${customerId}`,
			method: "GET",
			beforeSend: () => {
				setBusy("customer_analysis", true);
				$("#customer_analysis").html(spinnerHtml("جاري تحليل العميل..."));
			},
			success: (analysis) => {
				setBusy("customer_analysis", false);
				let riskClass = "info";
				if (analysis && analysis.risk_level === "high") riskClass = "danger";
				else if (analysis && analysis.risk_level === "medium") riskClass = "warning";

				const analysisHtml = `
                    <div class="alert alert-${riskClass} mt-3">
                        <h5><i class="fas fa-chart-line" aria-hidden="true"></i> تحليل العميل</h5>
                        <p><strong>الرصيد الحالي:</strong> ${esc(fmt(analysis && analysis.current_balance, 2))} ${esc(window._CURRENCY_SYMBOL || "₪")}</p>
                        <p><strong>متوسط تأخير الدفع:</strong> ${esc(analysis && analysis.avg_payment_delay_days)} يوم</p>
                        <p><strong>التوصية:</strong> ${esc(analysis && analysis.recommendation)}</p>
                    </div>
                 `;

				$("#customer_analysis").html(analysisHtml);
			},
			error: (xhr) => {
				setBusy("customer_analysis", false);
				showAiAlert($("#customer_analysis"), "warning", aiErrorText(xhr));
			},
		});
	}

	// اقتراح سعر الصرف
	function suggestExchangeRate(currency) {
		if (currency === (window._FX_FALLBACK_BASE || "ILS")) {
			const $exchangeRate = $("#exchange_rate");
			$exchangeRate.val("1.00");
			return;
		}

		$.ajax({
			url: `/ai/exchange-rate/${currency}`,
			method: "GET",
			beforeSend: () => {
				setBusy("exchange_rate", true);
				const $exchangeRate = $("#exchange_rate");
				$exchangeRate.parent().find("small").remove();
				$exchangeRate.after(spinnerHtml("جاري جلب سعر الصرف..."));
			},
			success: (response) => {
				setBusy("exchange_rate", false);
				const suggestion = response && response.data ? response.data : response;
				const $exchangeRate = $("#exchange_rate");
				$exchangeRate.val(fmt(suggestion && suggestion.suggested_rate, 6));

				const sourceInfo = `
                    <small class="text-muted d-block mt-1">
                        <i class="fas fa-info-circle" aria-hidden="true"></i> ${esc(suggestion && suggestion.source)}
                        ${suggestion && suggestion.count > 0 ? `(بناءً على ${esc(suggestion.count)} معاملات)` : ""}
                    </small>
                 `;

				$exchangeRate.parent().find("small").remove();
				$exchangeRate.after(sourceInfo);
			},
			error: (xhr) => {
				setBusy("exchange_rate", false);
				const $exchangeRate = $("#exchange_rate");
				$exchangeRate.parent().find("small").remove();
				$exchangeRate.after(
					`<small class="text-muted d-block mt-1" role="status">${esc(aiErrorText(xhr))}</small>`,
				);
			},
		});
	}

	// البحث في الأسواق العالمية (productId guarded truthy by the change handler)
	function searchGlobalMarket(productId, lineIndex) {
		const marketId = `market_info_${lineIndex}`;
		$.ajax({
			url: `/ai/search-market-price/${productId}`,
			method: "GET",
			beforeSend: () => {
				setBusy(marketId, true);
				$(`#${marketId}`).html(spinnerHtml("جاري البحث في الأسواق..."));
			},
			success: (result) => {
				setBusy(marketId, false);
				if (result && result.found && result.suggested_price_aed) {
					const btnId = `aiApplyMarket_${lineIndex}`;
					const marketInfo = `
                        <div class="alert alert-success alert-sm mt-2">
                            <strong>💰 سعر السوق العالمي:</strong><br>
                            <span class="badge badge-primary">${esc(fmt(result.average_price_usd, 2))} USD</span>
                            <span class="badge badge-info">${esc(fmt(result.suggested_price_aed, 2))} ${esc(window._FX_FALLBACK_BASE || "ILS")}</span><br>
                            <small>${esc(result.notes || "")}</small>
                            ${result.markets ? `<br><small>الأسواق: ${result.markets.map(esc).join(", ")}</small>` : ""}
                            <button type="button" id="${btnId}" class="btn btn-xs btn-success mt-1" data-price="${esc(fmt(result.suggested_price_aed, 2))}">
                                تطبيق السعر
                            </button>
                        </div>
                     `;
					$(`#${marketId}`).html(marketInfo);
					document.getElementById(btnId)?.addEventListener("click", () => {
						const p = parseFloat(document.getElementById(btnId)?.getAttribute("data-price")) || 0;
						window._applyMarketPrice(lineIndex, p);
					});
				} else if (result && result.message) {
					// Backend is honest about the feature state (e.g. قيد التطوير) — surface it as-is.
					$(`#${marketId}`).html(
						`<div class="alert alert-info alert-sm mt-2"><i class="fas fa-info-circle" aria-hidden="true"></i> ${esc(result.message)}</div>`,
					);
				}
			},
			error: (xhr) => {
				setBusy(marketId, false);
				showAiAlert($(`#${marketId}`), "warning", aiErrorText(xhr));
			},
		});
	}

	// معرفة التوافق (productId guarded truthy by the change handler)
	function findCompatibleVehicles(productId) {
		$.ajax({
			url: `/ai/find-compatible/${productId}`,
			method: "GET",
			beforeSend: () => {
				setBusy("compatible_vehicles", true);
				$("#compatible_vehicles").html(spinnerHtml("جاري البحث عن المركبات المتوافقة..."));
			},
			success: (result) => {
				setBusy("compatible_vehicles", false);
				if (result && result.found && result.vehicles && result.vehicles.length > 0) {
					let vehiclesHtml =
						'<div class="alert alert-info mt-2"><h6><i class="fas fa-car" aria-hidden="true"></i> متوافقة مع:</h6><ul class="mb-0">';

					result.vehicles.slice(0, 5).forEach((v) => {
						vehiclesHtml += `<li><strong>${esc(v.brand)}</strong>: ${v.models.map(esc).join(", ")} (${esc(v.years)})`;
						if (v.engine) vehiclesHtml += ` - ${esc(v.engine)}`;
						vehiclesHtml += "</li>";
					});

					if (result.total_count > 5) {
						vehiclesHtml += `<li class="text-muted">...و ${esc(result.total_count - 5)} أخرى</li>`;
					}

					vehiclesHtml += "</ul>";
					if (result.notes)
						vehiclesHtml += `<small class="text-muted">${esc(result.notes)}</small>`;
					vehiclesHtml += "</div>";

					$("#compatible_vehicles").html(vehiclesHtml);
				} else if (result && result.message) {
					// Backend is honest about the feature state (e.g. قيد التطوير) — surface it as-is.
					$("#compatible_vehicles").html(
						`<div class="alert alert-info mt-2"><i class="fas fa-info-circle" aria-hidden="true"></i> ${esc(result.message)}</div>`,
					);
				} else if (result && result.raw_response) {
					$("#compatible_vehicles").html(
						`<div class="alert alert-info mt-2">${esc(result.raw_response)}</div>`,
					);
				}
			},
			error: (xhr) => {
				setBusy("compatible_vehicles", false);
				showAiAlert($("#compatible_vehicles"), "warning", aiErrorText(xhr));
			},
		});
	}

	// Events
	$(document).on("change", "#customer_id", function () {
		const customerId = $(this).val();
		analyzeCustomer(customerId);

		// إعادة فحص الأسعار لجميع الأسطر
		$(".product-select").each(function (index) {
			const productId = $(this).val();
			if (productId) {
				checkPriceRecommendation(productId, customerId, index);
			}
		});
	});

	$(document).on("change", ".product-select", function () {
		const lineIndex = $(this).data("line-index");
		const productId = $(this).val();
		const customerId = $("#customer_id").val();

		if (productId && customerId) {
			checkPriceRecommendation(productId, customerId, lineIndex);
		}

		if (productId) {
			searchGlobalMarket(productId, lineIndex);
			findCompatibleVehicles(productId);
		}
	});

	$(document).on("change", ".quantity-input", function () {
		const lineIndex = $(this).data("line-index");
		const productId = $(`.product-select[data-line-index="${lineIndex}"]`).val();
		const quantity = parseFloat($(this).val()) || 0;

		if (productId && quantity > 0) {
			checkStockAlert(productId, quantity, lineIndex);
		}
	});

	$(document).on("change", "#currency", function () {
		const currency = $(this).val();
		suggestExchangeRate(currency);
	});

	// Initialize
	const $currency = $("#currency");
	if ($currency.length) {
		const initialCurrency = $currency.val();
		if (initialCurrency && initialCurrency !== (window._FX_FALLBACK_BASE || "ILS")) {
			suggestExchangeRate(initialCurrency);
		}
	}

	// Opt-in unsaved-changes guard for long owner forms (tenant create/edit).
	// The form is marked with data-unsaved-guard; a normal submit disables the
	// prompt so it never fires on the navigation the user just requested.
	$("form[data-unsaved-guard]").each(function () {
		let submitted = false;
		const snapshot = () => {
			const data = new FormData(this);
			return Array.from(data.entries())
				.map(([key, value]) => `${key}=${value}`)
				.sort()
				.join("|");
		};
		const initial = snapshot();
		this.addEventListener("submit", () => {
			submitted = true;
		});
		window.addEventListener("beforeunload", (e) => {
			if (submitted || snapshot() === initial) return;
			e.preventDefault();
			e.returnValue = "";
		});
	});
});

// تطبيق السعر الموصى به
function _applyRecommendedPrice(lineIndex, price) {
	const $unitPrice = $(`#unit_price_${lineIndex}`);
	const n = Number(price);
	if (!Number.isFinite(n)) return;
	$unitPrice.val(n.toFixed(2));
	$unitPrice.trigger("change");
	$(`.ai-recommendation`).fadeOut();
}

// تطبيق سعر السوق العالمي
function _applyMarketPrice(lineIndex, price) {
	const $unitPrice = $(`#unit_price_${lineIndex}`);
	const n = Number(price);
	if (!Number.isFinite(n)) return;
	$unitPrice.val(n.toFixed(2));
	$unitPrice.trigger("change");
	$(`#market_info_${lineIndex}`).fadeOut();
}

// Expose the handlers; generated badges use addEventListener (nonce-CSP-safe), no inline onclick.
window.applyRecommendedPrice = _applyRecommendedPrice;
window.applyMarketPrice = _applyMarketPrice;
