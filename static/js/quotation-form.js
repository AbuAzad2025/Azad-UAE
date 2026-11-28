(() => {
	const container = document.getElementById("lines-container");
	if (!container) return;

	let lineIndex = parseInt(container.dataset.nextIndex || "0", 10) || 0;
	const autoAdd = container.dataset.autoAdd === "1";
	// The route owns the search permission (manage_sales). The template passes
	// the authorized alias URL as a data attribute instead of a hardcoded
	// search URL, which requires view_reports and 403s for a normal seller.
	// Pages that do not supply the attribute keep the legacy URL scheme.
	const authorizedSearchUrl = container.dataset.searchUrl || "";
	const docDir =
		document.documentElement.dir ||
		((document.documentElement.lang || "ar") === "ar" ? "rtl" : "ltr");

	// The customer's type drives the suggested unit price (merchant => merchant price).
	function customerType() {
		const $sel = $("#f_customer_id");
		if (!$sel.length) return "regular";
		const data = $sel.select2 ? $sel.select2("data") : [];
		if (data?.length && data[0]?.customer_type) {
			return data[0].customer_type;
		}
		const opt = $sel.find("option:selected");
		return (opt.data("customer-type") || "regular").toString();
	}

	function initProductSelect($sel) {
		if (!$sel.length) return;
		if ($sel.hasClass("select2-hidden-accessible")) {
			$select2Destroy($sel);
		}
		const line = $sel.data("line");
		const $wh = container.querySelector
			? $(container).find(`.wh-select[data-line="${line}"]`)
			: null;
		const wid = $wh?.val() || "";
		const searchUrl =
			authorizedSearchUrl || (wid ? `/api/warehouses/${wid}/products` : "/api/v2/products/search");

		$sel.select2({
			ajax: {
				url: searchUrl,
				dataType: "json",
				delay: 300,
				data: (params) =>
					authorizedSearchUrl
						? {
								q: params.term || "",
								type: "products",
								warehouse_id: wid || undefined,
								page: params.page || 1,
							}
						: { q: params.term || "", page: params.page || 1 },
				processResults: (data) => {
					const payload = data?.data ?? data;
					const items = Array.isArray(payload)
						? payload
						: payload?.results || payload?.products || [];
					return {
						results: items.map((item) => ({
							id: item.id,
							text: item.text ? item.text : `${item.name || ""}${item.sku ? ` (${item.sku})` : ""}`,
							name: item.name || "",
							sku: item.sku || "",
							price: item.price || 0,
							merchant_price: item.merchant_price || null,
							cost_price: item.cost_price || 0,
							stock: item.stock || 0,
						})),
						pagination: { more: false },
					};
				},
				cache: true,
			},
			placeholder: window.t ? window.t("Search_Product") : "Search product",
			allowClear: true,
			minimumInputLength: 0,
			dir: docDir,
			width: "100%",
		});

		$sel.on("select2:select", (e) => {
			const item = e.params.data;
			const $row = $sel.closest(".quotation-line");
			const priceInput = $row.find('input[name$="-unit_price"]');
			const hint = $row.find(".price-hint");
			const costSpan = hint.find(".cost-val");
			const marginSpan = hint.find(".margin-val");
			const useBtn = hint.find(".use-cost-margin");

			// Suggested price based on the customer type.
			const isMerchant = customerType() === "merchant";
			let suggested = item.price || 0;
			if (isMerchant && item.merchant_price) {
				suggested = item.price * (1 - item.merchant_price / 100);
			}
			if (priceInput.length) {
				priceInput.val(suggested.toFixed(2));
			}

			// Hint: cost price + margin.
			const cost = parseFloat(item.cost_price || 0);
			const price = parseFloat(item.price || 0);
			const margin = price > 0 ? (((price - cost) / price) * 100).toFixed(1) : "0.0";
			costSpan.text(cost.toFixed(2));
			marginSpan.text(margin);
			useBtn.data("cost", cost);
			useBtn.data("margin", margin);
		});
	}

	function $select2Destroy($sel) {
		try {
			$sel.select2("destroy");
		} catch {
			/* noop */
		}
	}

	function reinitProductSelect($sel) {
		const line = $sel.data("line");
		const $wh = $(container).find(`.wh-select[data-line="${line}"]`);
		const wid = $wh?.val() || "";
		// Destroy + recreate by toggling the data attribute used by initProductSelect
		$sel.removeData("wh");
		$sel.data("wh", wid);
		initProductSelect($sel);
	}

	function addLine() {
		const tpl = document.getElementById("quotation-line-template");
		if (!tpl || !container) return;
		const html = tpl.innerHTML.replace(/__IDX__/g, String(lineIndex));
		const wrapper = document.createElement("div");
		wrapper.innerHTML = html.trim();
		const node = wrapper.firstElementChild;
		if (node) {
			container.appendChild(node);
			const $prod = $(node).find(".product-select");
			const $wh = $(node).find(".wh-select");
			// warehouse change -> re-init product select with the right search URL
			$wh.on("change", () => reinitProductSelect($prod));
			// use cost + margin button
			$(node)
				.find(".use-cost-margin")
				.on("click", function () {
					const cost = parseFloat($(this).data("cost") || 0);
					const margin = parseFloat($(this).data("margin") || 0) / 100;
					const price = cost * (1 + margin);
					const $row = $(this).closest(".quotation-line");
					$row.find('input[name$="-unit_price"]').val(price.toFixed(2));
				});
			lineIndex += 1;
			container.dataset.nextIndex = String(lineIndex);
			recalculateQuoteTotals();
		}
	}

	function removeLine(idx) {
		const el =
			typeof container.querySelector === "function"
				? container.querySelector(`:scope > .quotation-line[data-index="${idx}"]`)
				: null;
		if (!el) return;
		el.remove();
		renumberLines();
		recalculateQuoteTotals();
	}

	/**
	 * Make the submitted names contiguous again after a deletion. The server
	 * collects every numeric suffix, but keeping the DOM indices dense also
	 * keeps Select2/warehouse lookups (data-line) and the next addLine() index
	 * correct. Without this, deleting line 0 of [0,1,2] left [1,2] while
	 * data-next-index still said 3 and the remove buttons still pointed at
	 * their old positions.
	 */
	function renumberLines() {
		if (typeof container.querySelectorAll !== "function") return;
		const rows = Array.from(container.querySelectorAll(":scope > .quotation-line"));
		rows.forEach((row, newIndex) => {
			row.setAttribute("data-index", String(newIndex));
			row.querySelectorAll("[name]").forEach((field) => {
				field.name = field.name.replace(/^lines-\d+-/, `lines-${newIndex}-`);
			});
			row.querySelectorAll("[data-line]").forEach((node) => {
				node.setAttribute("data-line", String(newIndex));
			});
		});
		lineIndex = rows.length;
		container.dataset.nextIndex = String(lineIndex);
		syncWarehouseHidden();
	}

	function syncWarehouseHidden() {
		const hidden = document.getElementById("f_warehouse_id");
		const firstWh =
			typeof container.querySelector === "function" ? container.querySelector(".wh-select") : null;
		if (hidden && firstWh && !hidden.value) {
			hidden.value = firstWh.value || "";
		}
	}

	function recalculateQuoteTotals() {
		if (typeof container.querySelectorAll !== "function") return;
		let subtotal = 0;
		let discount = 0;
		let tax = 0;
		container.querySelectorAll(":scope > .quotation-line").forEach((row) => {
			const qty = parseFloat(row.querySelector('[name$="-quantity"]')?.value) || 0;
			const price = parseFloat(row.querySelector('[name$="-unit_price"]')?.value) || 0;
			const disc = parseFloat(row.querySelector('[name$="-discount_percent"]')?.value) || 0;
			const rate = parseFloat(row.querySelector('[name$="-tax_rate"]')?.value) || 0;
			const base = qty * price;
			const discAmount = (base * disc) / 100;
			subtotal += base;
			discount += discAmount;
			tax += ((base - discAmount) * rate) / 100;
			const lineSubtotal = row.querySelector(".line-subtotal");
			if (lineSubtotal) {
				lineSubtotal.textContent = (base - discAmount).toFixed(2);
			}
		});
		const set = (id, value) => {
			const el = document.getElementById(id);
			if (el) el.textContent = value.toFixed(2);
		};
		set("qt_subtotal", subtotal);
		set("qt_discount", discount);
		set("qt_tax", tax);
		set("qt_total", subtotal - discount + tax);
	}

	container.addEventListener("input", recalculateQuoteTotals);
	container.addEventListener("change", (event) => {
		if (event.target.classList.contains("wh-select")) {
			const hidden = document.getElementById("f_warehouse_id");
			if (hidden) hidden.value = event.target.value || "";
		}
		recalculateQuoteTotals();
	});

	window.addLine = addLine;
	window.removeLine = removeLine;

	// Auto-init Select2 on customer select (already handled by customer-select.js,
	// but re-run here to be safe in case it loaded after us).
	function initCustomerSelect() {
		if (typeof window.initCustomerSelect === "function") {
			window.initCustomerSelect();
		}
	}

	// Initialize product selects already in the DOM (edit mode).
	function initExistingLines() {
		$(container)
			.find(".product-select")
			.each(function () {
				initProductSelect($(this));
			});
		$(container)
			.find(".wh-select")
			.each(function () {
				const line = $(this).data("line");
				const $prod = $(container).find(`.product-select[data-line="${line}"]`);
				$(this).on("change", () => reinitProductSelect($prod));
			});
		$(container)
			.find(".use-cost-margin")
			.each(function () {
				$(this).on("click", function () {
					const cost = parseFloat($(this).data("cost") || 0);
					const margin = parseFloat($(this).data("margin") || 0) / 100;
					const price = cost * (1 + margin);
					const $row = $(this).closest(".quotation-line");
					$row.find('input[name$="-unit_price"]').val(price.toFixed(2));
				});
			});
	}

	$(document).ready(() => {
		setTimeout(() => {
			initCustomerSelect();
			initExistingLines();
			syncWarehouseHidden();
			if (autoAdd) {
				addLine();
			} else {
				recalculateQuoteTotals();
			}
		}, 250);
	});
})();
