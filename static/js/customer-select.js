(($) => {
	// =====================================
	// UNIVERSAL SMART SEARCH SYSTEM
	// =====================================

	const SmartSearch = {
		// Escape untrusted server-provided fields before they are interpolated
		// into Select2 option/template HTML (defense against stored XSS via
		// customer/supplier/product names, phones and codes).
		esc: (v) =>
			String(v == null ? "" : v)
				.replace(/&/g, "&amp;")
				.replace(/</g, "&lt;")
				.replace(/>/g, "&gt;")
				.replace(/"/g, "&quot;")
				.replace(/'/g, "&#39;"),

		// The <html dir> is rendered from is_rtl by base.html; derive Select2's
		// direction from it instead of forcing RTL for every tenant/language.
		dir: () => (document.documentElement.getAttribute("dir") === "rtl" ? "rtl" : "ltr"),

		// Select2 infinite scroll needs the next page number (or false).
		hasMore: (payload, currentPage) => {
			const meta = payload && payload.meta && payload.meta.pagination;
			if (!meta) return false;
			return meta.has_next || (meta.page && meta.pages && meta.page < meta.pages)
				? (meta.page || currentPage || 1) + 1
				: false;
		},

		// =====================================
		// CUSTOMER SEARCH
		// =====================================
		initCustomerSearch: () => {
			$(".customer-select").each(function () {
				const $select = $(this);
				if ($select.hasClass("select2-hidden-accessible")) {
					$select.select2("destroy");
				}
				if (!$select.attr("aria-label") && !$select.attr("aria-labelledby")) {
					$select.attr("aria-label", window.t("search_customers"));
				}

				$select.select2({
					ajax: {
						url: "/customers/api/search",
						dataType: "json",
						delay: 300,
						data: (params) => ({
							q: params.term || "",
							page: params.page || 1,
						}),
						processResults: (data, params) => {
							const items = Array.isArray(data) ? data : data?.data || data.results || [];
							return {
								results: items.map((item) => ({
									id: item.id,
									text: item.text
										? SmartSearch.esc(item.text)
										: `${SmartSearch.esc(item.name)}${item.phone ? ` - ${SmartSearch.esc(item.phone)}` : ""}`,
									name: SmartSearch.esc(item.name),
									phone: SmartSearch.esc(item.phone || ""),
									balance: item.balance || 0,
								})),
								pagination: { more: SmartSearch.hasMore(data, params && params.page) },
							};
						},
						cache: true,
					},
					placeholder: window.t("search_customers"),
					allowClear: true,
					minimumInputLength: 0,
					dir: SmartSearch.dir(),
					width: "100%",
					templateResult: SmartSearch.formatCustomerResult,
					templateSelection: SmartSearch.formatCustomerSelection,
				});
			});
		},

		// =====================================
		// SUPPLIER SEARCH
		// =====================================
		initSupplierSearch: () => {
			$(".supplier-select").each(function () {
				const $select = $(this);
				if ($select.hasClass("select2-hidden-accessible")) {
					$select.select2("destroy");
				}
				if (!$select.attr("aria-label") && !$select.attr("aria-labelledby")) {
					$select.attr("aria-label", window.t("search_suppliers"));
				}

				$select.select2({
					ajax: {
						url: "/suppliers/api/search",
						dataType: "json",
						delay: 300,
						data: (params) => ({
							q: params.term || "",
							page: params.page || 1,
						}),
						processResults: (data) => {
							const items = Array.isArray(data) ? data : data?.data || data.results || [];
							return {
								results: items.map((item) => ({
									id: item.id,
									text: item.text
										? SmartSearch.esc(item.text)
										: `${SmartSearch.esc(item.name)}${item.phone ? ` - ${SmartSearch.esc(item.phone)}` : ""}`,
									name: SmartSearch.esc(item.name),
									phone: SmartSearch.esc(item.phone || ""),
									balance: item.balance || 0,
								})),
								pagination: { more: false },
							};
						},
						cache: true,
					},
					placeholder: window.t("search_suppliers"),
					allowClear: true,
					minimumInputLength: 0,
					dir: SmartSearch.dir(),
					width: "100%",
					templateResult: SmartSearch.formatSupplierResult,
					templateSelection: SmartSearch.formatSupplierSelection,
				});
			});
		},

		// =====================================
		// PRODUCT SEARCH
		// =====================================
		initProductSearch: () => {
			$(".product-select").each(function () {
				const $select = $(this);
				if ($select.hasClass("select2-hidden-accessible")) {
					$select.select2("destroy");
				}
				if (!$select.attr("aria-label") && !$select.attr("aria-labelledby")) {
					$select.attr("aria-label", window.t("search_products"));
				}

				$select.select2({
					ajax: {
						url: "/products/api/search",
						dataType: "json",
						delay: 300,
						data: (params) => ({
							q: params.term || "",
							page: params.page || 1,
						}),
						processResults: (data) => {
							// /products/api/search wraps rows in {data: [...], success: true};
							// accept the bare array and the Select2 {results: [...]} shape too.
							const items = Array.isArray(data) ? data : data?.data || data.results || [];
							const results = {
								results: items.map((item) => ({
									id: item.id,
									text: item.text
										? SmartSearch.esc(item.text)
										: `${SmartSearch.esc(item.name)} (${SmartSearch.esc(item.code || "")})`,
									name: SmartSearch.esc(item.name),
									code: SmartSearch.esc(item.code || ""),
									price: item.price || 0,
									stock: item.stock || 0,
								})),
								pagination: { more: false },
							};
							return results;
						},
						cache: true,
					},
					placeholder: window.t("search_products"),
					allowClear: true,
					minimumInputLength: 0,
					dir: SmartSearch.dir(),
					width: "100%",
					templateResult: SmartSearch.formatProductResult,
					templateSelection: SmartSearch.formatProductSelection,
				});
			});
		},

		// =====================================
		// FORMATTING FUNCTIONS
		// =====================================
		formatCustomerResult: (item) => {
			if (item.loading) return window.t("searching");
			if (!item.id) return item.text;

			const balance = parseFloat(item.balance || 0);
			const balanceText =
				balance !== 0
					? ` (${balance > 0 ? "+" : ""}${balance.toFixed(2)} ${window._CURRENCY_SYMBOL || "₪"})`
					: "";

			return $(`
        <div class="d-flex justify-content-between align-items-center">
          <div>
            <i class="fas fa-user me-2"></i>
            <strong>${item.name}</strong>
            ${item.phone ? `<br><small class="text-muted">${item.phone}</small>` : ""}
          </div>
          <div class="text-end">
            <small class="text-muted">${balanceText}</small>
          </div>
        </div>
      `);
		},

		formatCustomerSelection: (item) => {
			if (!item.id) return item.text;
			return item.name + (item.phone ? ` - ${item.phone}` : "");
		},

		formatSupplierResult: (item) => {
			if (item.loading) return window.t("searching");
			if (!item.id) return item.text;

			const balance = parseFloat(item.balance || 0);
			const balanceText =
				balance !== 0
					? ` (${balance > 0 ? "+" : ""}${balance.toFixed(2)} ${window._CURRENCY_SYMBOL || "₪"})`
					: "";

			return $(`
        <div class="d-flex justify-content-between align-items-center">
          <div>
            <i class="fas fa-truck me-2"></i>
            <strong>${item.name}</strong>
            ${item.phone ? `<br><small class="text-muted">${item.phone}</small>` : ""}
          </div>
          <div class="text-end">
            <small class="text-muted">${balanceText}</small>
        </div>
      </div>
      `);
		},

		formatSupplierSelection: (item) => {
			if (!item.id) return item.text;
			return item.name + (item.phone ? ` - ${item.phone}` : "");
		},

		formatProductResult: (item) => {
			if (item.loading) return window.t("searching");
			if (!item.id) return item.text;

			const stock = parseFloat(item.stock || 0);
			const stockText = stock > 0 ? `${stock} ${window.t("in_stock")}` : window.t("out_of_stock");
			const stockClass = stock > 0 ? "text-success" : "text-danger";

			return $(`
        <div class="d-flex justify-content-between align-items-center">
          <div>
            <i class="fas fa-box me-2"></i>
            <strong>${item.name}</strong>
            ${item.code ? `<br><small class="text-muted">${item.code}</small>` : ""}
          </div>
          <div class="text-end">
            <small class="${stockClass}">${stockText}</small>
            <br><small class="text-muted">${parseFloat(item.price || 0).toFixed(2)} ${window._CURRENCY_SYMBOL || "₪"}</small>
          </div>
        </div>
      `);
		},

		formatProductSelection: (item) => {
			if (!item.id) return item.text;
			return item.name + (item.code ? ` (${item.code})` : "");
		},

		// =====================================
		// INITIALIZATION
		// =====================================
		init: function () {
			// تهيئة جميع أنواع البحث
			this.initCustomerSearch();
			this.initSupplierSearch();
			this.initProductSearch();
		},
	};

	// =====================================
	// AUTO-INITIALIZATION
	// =====================================

	$(document).ready(() => {
		// تأخير بسيط للتأكد من تحميل جميع الملفات
		setTimeout(() => {
			SmartSearch.init();
		}, 100);
	});

	// تهيئة فورية عند تحميل الصفحة
	$(window).on("load", () => {
		SmartSearch.init();
	});

	// =====================================
	// GLOBAL EXPORTS
	// =====================================

	window.SmartSearch = SmartSearch;
	window.initCustomerSelect = SmartSearch.initCustomerSearch;
	window.initSupplierSelect = SmartSearch.initSupplierSearch;
	window.initProductSelect = SmartSearch.initProductSearch;
})(jQuery);
