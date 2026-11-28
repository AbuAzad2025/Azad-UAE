(($) => {
	if (!$) return;

	// Socket notifications are untrusted input rendered into jQuery HTML.
	const escapeHtml = (value) =>
		typeof window.AzadUtils?.escapeHtml === "function"
			? window.AzadUtils.escapeHtml(value)
			: String(value == null ? "" : value)
					.replace(/&/g, "&amp;")
					.replace(/</g, "&lt;")
					.replace(/>/g, "&gt;")
					.replace(/"/g, "&quot;")
					.replace(/'/g, "&#39;");

	$(() => {
		const observer = new MutationObserver(() => {
			if (window._mutationPending) return;
			window._mutationPending = true;
			setTimeout(() => {
				window._mutationPending = false;
				initAll(document);
			}, 60);
		});
		observer.observe(document.body, { childList: true, subtree: true });

		$(document).on("shown.bs.modal", (e) => initAll(e.target || document));

		initAll(document);

		// Enhanced performance optimizations
		initPerformanceOptimizations();

		// Initialize real-time notifications
		initNotifications();
	});

	function initAll(root) {
		initModalStacking(root);
		installBootstrapCompat(root);
		initDataTables(root);
		initDatepickers(root);
		initSelect2Basic(root);
		initTooltips(root);
		initPerformanceOptimizations(root);
		initAjaxSelects(root);
		initConfirmForms(root);
		initBtnLoading(root);
	}

	function initModalStacking(root) {
		if (!$?.fn?.modal) return;

		ensureModalCompatStyles();

		const $root = root?.nodeType ? $(root) : $(document);
		$root.find(".modal").each(function () {
			normalizeModalParent($(this));
		});

		if (window.__azadModalStackingBound) return;
		window.__azadModalStackingBound = true;

		$(document)
			.on("show.bs.modal", ".modal", function () {
				const $modal = $(this);
				normalizeModalParent($modal);
				$("body").addClass("azad-modal-open");
			})
			.on("shown.bs.modal", ".modal", () => {
				fixModalLayering();
			})
			.on("hidden.bs.modal", ".modal", () => {
				window.setTimeout(cleanupModalArtifacts, 0);
			});
	}

	function ensureModalCompatStyles() {
		if (document.getElementById("azad-modal-compat-style")) return;

		const style = document.createElement("style");
		style.id = "azad-modal-compat-style";
		style.textContent = [
			".modal-backdrop { z-index: 2040 !important; }",
			".modal { z-index: 2050 !important; }",
			".modal-dialog, .modal-content { pointer-events: auto; }",
		].join("\n");
		document.head.appendChild(style);
	}

	function normalizeModalParent($modal) {
		if (!$modal?.length) return;
		if ($modal.parent()[0] !== document.body) {
			$modal.appendTo(document.body);
		}
	}

	function fixModalLayering() {
		const modalBase = 2050;
		$(".modal.show").each(function (index) {
			$(this).css("z-index", modalBase + index * 20);
		});
		$(".modal-backdrop").each(function (index) {
			$(this).css("z-index", modalBase - 10 + index * 20);
		});
	}

	function cleanupModalArtifacts() {
		if ($(".modal.show").length === 0) {
			$(".modal-backdrop").remove();
			$("body").removeClass("modal-open azad-modal-open").css("padding-right", "");
			return;
		}
		fixModalLayering();
	}

	function installBootstrapCompat(root) {
		if (!$?.fn) return;

		const $root = root?.nodeType ? $(root) : $(document);

		$root.find("[data-bs-toggle]").each(function () {
			const $el = $(this);
			if (!$el.attr("data-toggle")) {
				$el.attr("data-toggle", $el.attr("data-bs-toggle"));
			}
		});

		$root.find("[data-bs-target]").each(function () {
			const $el = $(this);
			if (!$el.attr("data-target")) {
				$el.attr("data-target", $el.attr("data-bs-target"));
			}
		});

		$root.find("[data-bs-dismiss]").each(function () {
			const $el = $(this);
			if (!$el.attr("data-dismiss")) {
				$el.attr("data-dismiss", $el.attr("data-bs-dismiss"));
			}
		});

		$root.find(".btn-close").each(function () {
			const $btn = $(this);
			if (!$btn.hasClass("close")) {
				$btn.addClass("close");
			}
			if (!$btn.attr("type")) {
				$btn.attr("type", "button");
			}
			if (!$btn.attr("aria-label")) {
				$btn.attr("aria-label", "Close");
			}
			if (!$btn.attr("data-dismiss") && $btn.attr("data-bs-dismiss")) {
				$btn.attr("data-dismiss", $btn.attr("data-bs-dismiss"));
			}
			if ($btn[0] && !$btn[0].children.length && !$btn.text().trim()) {
				$btn.html('<span aria-hidden="true">&times;</span>');
			}
		});

		installBootstrapFacade();
	}

	function installBootstrapFacade() {
		// The caller (installBootstrapCompat) already checked $.fn, so the old
		// re-entry guard here could never be false.
		if (!window.__bootstrapCompatDelegatesBound) {
			window.__bootstrapCompatDelegatesBound = true;

			$(document)
				.on("click", '[data-bs-toggle="modal"]', function (e) {
					const target = $(this).attr("data-bs-target") || $(this).attr("href");
					if (!target || target === "#") return;
					e.preventDefault();
					$(target).modal("show");
				})
				.on("click", '[data-bs-dismiss="modal"]', function (e) {
					e.preventDefault();
					$(this).closest(".modal").modal("hide");
				})
				.on("click", '[data-bs-dismiss="alert"]', function (e) {
					e.preventDefault();
					$(this).closest(".alert").alert("close");
				})
				.on("click", '[data-bs-toggle="tab"], [data-bs-toggle="pill"]', function (e) {
					e.preventDefault();
					$(this).tab("show");
				});
		}

		window.bootstrap = window.bootstrap || {};

		if (!window.bootstrap.Modal && $.fn.modal) {
			function Modal(element) {
				this._element = element;
			}
			Modal.prototype.show = function () {
				$(this._element).modal("show");
			};
			Modal.prototype.hide = function () {
				$(this._element).modal("hide");
			};
			Modal.prototype.toggle = function () {
				$(this._element).modal("toggle");
			};
			Modal.prototype.dispose = function () {
				$(this._element).modal("hide");
			};
			Modal.getInstance = (element) => ($(element).data("bs.modal") ? new Modal(element) : null);
			Modal.getOrCreateInstance = (element) => new Modal(element);
			window.bootstrap.Modal = Modal;
		}

		if (!window.bootstrap.Tooltip && $.fn.tooltip) {
			function Tooltip(element, options) {
				this._element = element;
				$(element).tooltip(options || {});
			}
			Tooltip.prototype.show = function () {
				$(this._element).tooltip("show");
			};
			Tooltip.prototype.hide = function () {
				$(this._element).tooltip("hide");
			};
			Tooltip.prototype.toggle = function () {
				$(this._element).tooltip("toggle");
			};
			Tooltip.prototype.dispose = function () {
				$(this._element).tooltip("dispose");
			};
			Tooltip.getInstance = (element) =>
				$(element).data("bs.tooltip") ? new Tooltip(element) : null;
			Tooltip.getOrCreateInstance = (element, options) => new Tooltip(element, options);
			window.bootstrap.Tooltip = Tooltip;
		}

		if (!window.bootstrap.Tab && $.fn.tab) {
			function Tab(element) {
				this._element = element;
			}
			Tab.prototype.show = function () {
				$(this._element).tab("show");
			};
			Tab.getInstance = (element) => ($(element).data("bs.tab") ? new Tab(element) : null);
			Tab.getOrCreateInstance = (element) => new Tab(element);
			window.bootstrap.Tab = Tab;
		}

		if (!window.bootstrap.Alert && $.fn.alert) {
			function Alert(element) {
				this._element = element;
			}
			Alert.prototype.close = function () {
				$(this._element).alert("close");
			};
			Alert.getInstance = (element) => ($(element).data("bs.alert") ? new Alert(element) : null);
			Alert.getOrCreateInstance = (element) => new Alert(element);
			window.bootstrap.Alert = Alert;
		}
	}

	function initTooltips(root) {
		if (!$.fn.tooltip) return;
		const $root = root?.nodeType ? $(root) : $(document);
		$root.find('[data-toggle="tooltip"]').each(function () {
			const $el = $(this);
			if ($el.data("bs.tooltip")) return;
			$el.tooltip({ trigger: "hover", html: true });
		});
	}

	// Several list templates render an empty-state <tr><td colspan="N">…</td></tr>
	// and then call $table.DataTable() directly. DataTables maps that single cell
	// onto the first column and throws "_DT_CellIndex". Strip such rows before
	// any initialisation (this also covers the app's own auto-init below).
	if ($.fn.DataTable && !$.fn.DataTable.__azadEmptyRowGuard) {
		const originalDataTable = $.fn.DataTable;
		const guardedDataTable = function (...args) {
			this.each(function () {
				const $rows = $(this).find("tbody tr");
				const rows = $rows.toArray();
				if (
					rows.length > 0 &&
					rows.every((tr) => {
						const cells = tr.children;
						return cells.length === 1 && cells[0].hasAttribute("colspan");
					})
				) {
					$rows.remove();
				}
			});
			return originalDataTable.apply(this, args);
		};
		Object.assign(guardedDataTable, originalDataTable);
		guardedDataTable.__azadEmptyRowGuard = true;
		$.fn.DataTable = guardedDataTable;
	}

	function initDataTables(root) {
		if (!$.fn.DataTable) return;
		$(root)
			.find(".datatable")
			.each(function () {
				const $tbl = $(this);
				if ($.fn.DataTable.isDataTable(this)) return;
				if ($tbl.data("dt-initialized")) return;
				// An empty-state row spanning every column is not a data row.
				// DataTables tries to map its single cell to the first column and
				// throws "_DT_CellIndex"; leave such tables alone so the message
				// stays visible instead.
				const $rows = $tbl.find("tbody tr");
				const onlySpannedEmptyRow =
					$rows.length > 0 &&
					Array.from($rows).every((tr) => {
						const cells = tr.children;
						return cells.length === 1 && cells[0].hasAttribute("colspan");
					});
				if (onlySpannedEmptyRow) return;
				$tbl.data("dt-initialized", 1);

				const hasButtons = $.fn.dataTable?.Buttons;
				const pageLen = +$tbl.data("page-length") || 10;
				const orderAttr = String($tbl.data("order") || "").trim();
				const matchOrder = orderAttr.match(/^(\d+)\s*,\s*(asc|desc)$/i);
				const order = matchOrder ? [[+matchOrder[1], matchOrder[2].toLowerCase()]] : [];

				const noSortIdx = $tbl
					.find("thead th.dt-nosort")
					.map((i, _el) => i)
					.get();

				const actionIdx = $tbl
					.find("thead th")
					.map((i, el) => {
						const $th = $(el);
						const cls = $th.attr("class") || "";
						const txt = $th.text().trim();
						const hasCog = $th.find(".fa-cog").length > 0;
						if (/actions|erp-col-actions/.test(cls) || /action|إجراء/i.test(txt) || hasCog) {
							return i;
						}
						return null;
					})
					.get()
					.filter((i) => i !== null);

				const columnDefs = [];
				if (noSortIdx.length) {
					columnDefs.push({ orderable: false, targets: noSortIdx });
				}
				if (actionIdx.length) {
					columnDefs.push({ responsivePriority: 1, targets: actionIdx });
				}

				$tbl.DataTable({
					dom: hasButtons ? "Bfrtip" : "frtip",
					buttons: hasButtons
						? [
								{
									extend: "excelHtml5",
									text: '<i class="fas fa-file-excel"></i> Excel',
								},
								{
									extend: "print",
									text: `<i class="fas fa-print"></i> ${window.t("Print")}`,
									customize: (win) => {
										applyDataTablePrintStyles(win);
									},
								},
							]
						: [],
					pageLength: pageLen,
					responsive: true,
					autoWidth: false,
					language:
						getCurrentLanguage() === "ar" ? { url: "/static/datatables/Arabic.json" } : undefined,
					order,
					columnDefs: columnDefs.length ? columnDefs : [],
				});
			});
	}

	function initDatepickers(root) {
		if (!$.fn.datepicker) return;
		$(root)
			.find(".datepicker")
			.each(function () {
				const $el = $(this);
				if ($el.data("dp-initialized")) return;
				$el.data("dp-initialized", 1).datepicker({
					format: "yyyy-mm-dd",
					autoclose: true,
					language: getCurrentLanguage(),
					orientation: "auto right",
					todayHighlight: true,
				});
			});
	}

	function initSelect2Basic(root) {
		if (!$.fn.select2) return;
		// تجنب التداخل مع customer-select.js و supplier-select
		$(root)
			.find("select.select2:not(.ajax-select):not(.customer-select):not(.supplier-select)")
			.not(".select2-hidden-accessible")
			.each(function () {
				const $el = $(this);
				if ($el.data("s2-initialized")) return;
				$el.data("s2-initialized", 1);
				const parent = $el.closest(".modal");
				$el.select2({
					dir: getCurrentLanguage() === "ar" ? "rtl" : "ltr",
					width: "100%",
					language: getCurrentLanguage(),
					placeholder: $el.attr("placeholder") || window.t("select_placeholder"),
					allowClear:
						String($el.data("allow-clear") || "").toLowerCase() === "true" ||
						$el.data("allowClear") === 1,
					dropdownParent: parent.length ? parent : $(document.body),
				});
			});
	}

	function initAjaxSelects(root) {
		if (!$.fn.select2) return;
		// تجنب التداخل مع customer-select.js و supplier-select
		$(root)
			.find("select.ajax-select:not(.customer-select):not(.supplier-select)")
			.each(function () {
				const $el = $(this);
				if ($el.data("s2-initialized")) return;
				$el.data("s2-initialized", 1);

				const url = $el.data("url") || $el.data("endpoint");
				if (!url) return;

				const parent = $el.closest(".modal");
				const delay = +$el.data("delay") || 250;
				const limit = +$el.data("limit") || 20;
				const minLen = +$el.data("min-length") || 0;

				$el.select2({
					dir: getCurrentLanguage() === "ar" ? "rtl" : "ltr",
					width: "100%",
					language: getCurrentLanguage(),
					placeholder: $el.attr("placeholder") || window.t("select_placeholder"),
					allowClear:
						String($el.data("allow-clear") || "").toLowerCase() === "true" ||
						$el.data("allowClear") === 1,
					minimumInputLength: minLen,
					dropdownParent: parent.length ? parent : $(document.body),
					ajax: {
						url,
						dataType: "json",
						delay,
						cache: true,
						data: (params) => ({ q: params.term || "", limit }),
						processResults: (data) => ({
							results: (Array.isArray(data) ? data : data.results || data.data || []).map((x) => ({
								id: x.id,
								text: x.text || x.name || String(x.id),
							})),
						}),
					},
				});

				const val = $el.val();
				const txt = $el.data("initial-text");
				if (val && txt && !$el.find(`option[value="${val}"]`).length) {
					$el.append(new Option(txt, val, true, true));
					$el.trigger("change");
				}
			});
	}

	function initConfirmForms(root) {
		$(root)
			.find("form[data-confirm]")
			.each(function () {
				const $form = $(this);
				if ($form.data("confirm-bound")) return;
				$form.data("confirm-bound", 1).on("submit", (e) => {
					const msg = $form.data("confirm");
					if (msg && !confirm(msg)) {
						// The busy state is applied after confirmation in
						// base.html; make sure a cancelled submit leaves none.
						if (typeof window.azResetSubmitBusy === "function") {
							window.azResetSubmitBusy($form[0]);
						}
						e.preventDefault();
						e.stopImmediatePropagation();
					}
				});
			});
	}

	function initBtnLoading(root) {
		$(root)
			.find(".btn-loading")
			.each(function () {
				const $btn = $(this);
				if ($btn.data("loading-bound")) return;
				$btn.data("loading-bound", 1).on("click", () => {
					if ($btn.prop("disabled")) return;
					const original = $btn.html();
					$btn
						.data("original-html", original)
						.prop("disabled", true)
						.attr("aria-busy", "true")
						.html(
							`<span class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span> ${window.t("processing")}`,
						);
					setTimeout(() => {
						if (!$btn.closest("form").length) {
							$btn.prop("disabled", false).attr("aria-busy", "false").html(original);
						}
					}, 10000);
				});
			});
	}

	// Enhanced performance optimizations
	function initPerformanceOptimizations(root) {
		// Lazy loading for images
		if ("IntersectionObserver" in window) {
			const imageObserver = new IntersectionObserver((entries, _observer) => {
				entries.forEach((entry) => {
					if (entry.isIntersecting) {
						const img = entry.target;
						img.src = img.dataset.src;
						img.classList.remove("lazy");
						imageObserver.unobserve(img);
					}
				});
			});

			$(root)
				.find("img[data-src]")
				.each(function () {
					imageObserver.observe(this);
				});
		}

		// Debounced search
		let searchTimeout;
		$(root)
			.find("[data-search]")
			.off(".erpSearch")
			.on("input.erpSearch", function () {
				clearTimeout(searchTimeout);
				const $this = $(this);
				searchTimeout = setTimeout(() => {
					performSearch($this.val(), $this.data("search"));
				}, 300);
			});

		// Auto-save forms
		$(root)
			.find("[data-autosave]")
			.off(".erpAutoSave")
			.on(
				"input change.erpAutoSave",
				debounce(function () {
					saveFormData($(this).closest("form"));
				}, 1000),
			);
	}

	function performSearch(query, target) {
		if (query.length < 2) return;

		const $container = $(`[data-search-target="${target}"]`);
		$container.html('<div class="text-center"><div class="spinner-border"></div></div>');

		$.get("/api/search", { type: target, q: query })
			.done((data) => {
				if (data.html) {
					$container.html(data.html);
				} else if (data.results?.length) {
					// API text is untrusted: build nodes with text() instead of
					// concatenating it into an HTML string.
					const $list = $('<ul class="list-group">');
					data.results.forEach((r) => {
						const $item = $(
							'<li class="list-group-item d-flex justify-content-between align-items-center">',
						);
						$item.append(document.createTextNode(r.text || r.name || ""));
						if (r.phone) {
							$item.append($("<span>").addClass("badge badge-secondary").text(r.phone));
						}
						$list.append($item);
					});
					$container.empty().append($list);
				} else {
					$container.html(window.t("no_results"));
				}
			})
			.fail(() => {
				$container.html(`<div class="alert alert-danger">${window.t("search_error")}</div>`);
			});
	}

	function saveFormData($form) {
		const formData = $form
			.find("input, select, textarea")
			.not(
				'[type="password"], [type="hidden"], [name*="csrf"], [name*="token"], [name*="secret"], [name*="api_key"], [name*="password"]',
			)
			.serialize();
		localStorage.setItem(`form_${$form.attr("id")}`, formData);
		showNotification(window.t("saved_locally"), window.t("autosaved_locally"), "success");
	}

	function debounce(func, wait) {
		let timeout;
		return function executedFunction(...args) {
			const later = () => {
				clearTimeout(timeout);
				func(...args);
			};
			clearTimeout(timeout);
			timeout = setTimeout(later, wait);
		};
	}

	function initNotifications() {
		if (typeof io === "undefined") {
			// Socket.IO غير مطلوب للنظام الأساسي
			return;
		}

		const socket = io();

		// إشعارات المستخدم (server sends {message, type} — no title field)
		socket.on("notification", (data) => {
			showNotification(data.message, "", data.type);
		});

		// إشعارات عامة
		socket.on("broadcast_notification", (data) => {
			showNotification(data.message, "", data.type);
		});

		// تنبيهات النظام
		socket.on("system_alert", (data) => {
			showSystemAlert(data.message, data.severity);
		});

		// اتصال المستخدم بالغرفة (server listens for subscribe_notifications)
		socket.emit("subscribe_notifications", {});
	}

	function showNotification(title, message, type = "info") {
		const alertClass =
			{
				success: "alert-success",
				error: "alert-danger",
				warning: "alert-warning",
				info: "alert-info",
			}[type] || "alert-info";

		const icon =
			{
				success: "fas fa-check-circle",
				error: "fas fa-exclamation-circle",
				warning: "fas fa-exclamation-triangle",
				info: "fas fa-info-circle",
			}[type] || "fas fa-info-circle";

		const $notification = $(`
      <div class="alert ${alertClass} alert-dismissible fade show notification-toast" role="alert">
        <i class="${icon} me-2"></i>
        <strong>${escapeHtml(title)}</strong><br>
        ${escapeHtml(message)}
        <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
      </div>
    `);

		// إضافة للصفحة
		let $container = $("#notification-container");
		if ($container.length === 0) {
			$container = $(
				'<div id="notification-container" style="position: fixed; top: 20px; inset-inline-end: 20px; z-index: 9999; max-width: 350px; direction: inherit;"></div>',
			);
			$("body").append($container);
		}

		$container.append($notification);

		// إزالة تلقائية
		setTimeout(() => {
			$notification.alert("close");
		}, 5000);
	}

	function showSystemAlert(message, severity = "warning") {
		const alertClass =
			{
				critical: "alert-danger",
				warning: "alert-warning",
				info: "alert-info",
			}[severity] || "alert-warning";

		const icon =
			{
				critical: "fas fa-exclamation-triangle",
				warning: "fas fa-exclamation-triangle",
				info: "fas fa-info-circle",
			}[severity] || "fas fa-exclamation-triangle";

		const $alert = $(`
      <div class="alert ${alertClass} alert-dismissible fade show system-alert" role="alert">
        <i class="${icon} me-2"></i>
        <strong>${window.t("system_alert")}:</strong> ${escapeHtml(message)}
        <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
      </div>
    `);

		// إضافة للصفحة
		let $container = $("#system-alert-container");
		if ($container.length === 0) {
			$container = $(
				'<div id="system-alert-container" style="position: fixed; top: 20px; inset-inline-start: 20px; z-index: 9999; max-width: 400px; direction: inherit;"></div>',
			);
			$("body").append($container);
		}

		$container.append($alert);

		// إزالة تلقائية
		setTimeout(() => {
			$alert.alert("close");
		}, 10000);
	}

	// ── Shared print helpers ──

	/**
	 * AzadPrint.printPageReport() - clean window.print() for report/ledger pages.
	 * Adds .is-printing class to body before print, removes after.
	 * Use with: <button onclick="AzadPrint.printPageReport()">
	 */
	// noinspection JSUnusedGlobalSymbols
	window.AzadPrint = {
		printPageReport: () => {
			document.body.classList.add("is-printing-report");
			setTimeout(() => {
				window.print();
				setTimeout(() => {
					document.body.classList.remove("is-printing-report");
				}, 500);
			}, 100);
		},
		printElement: (selector, options) => {
			const $el = $(selector);
			if (!$el.length) return;
			const $clone = $el.clone();
			const $printWin = window.open("", "_blank", "width=1200,height=800");
			if (!$printWin) return;
			const _printDoc = $printWin.document;
			_printDoc.open();
			_printDoc.write(
				`<!DOCTYPE html><html dir="rtl"><head><title>${options?.title || window.t("Print")}</title>`,
			);
			_printDoc.write(
				'<style>body { font-family: "Cairo", Tahoma, sans-serif; font-size: 10pt; direction: rtl; background: #fff; padding: 10mm; } table { width: 100%; border-collapse: collapse; } th, td { border: 1px solid #adb5bd; padding: 2mm 3mm; text-align: center; word-break: break-word; overflow-wrap: anywhere; } thead th { background: ' +
					(options?.headerColor || "#0d6efd") +
					"; color: #fff; } thead { display: table-header-group; } tfoot { display: table-footer-group; } tr { page-break-inside: avoid; } @page { size: A4 landscape; margin: 10mm; }</style></head><body>",
			);
			_printDoc.write($clone[0].outerHTML);
			_printDoc.write("</body></html>");
			_printDoc.close();
			setTimeout(() => {
				$printWin.print();
				$printWin.close();
			}, 500);
		},
	};

	// Shared print styles for DataTables print windows
	window.applyDataTablePrintStyles = (win) => {
		if (!win?.document) return;
		const css = [
			"@page { size: A4 landscape; margin: 10mm; }",
			'body { font-size: 9pt; direction: rtl; font-family: "Cairo", "Tahoma", sans-serif; -webkit-print-color-adjust: exact; background: #fff; }',
			"h1 { text-align: center; font-size: 12pt; margin-bottom: 3mm; }",
			".table-responsive { overflow: visible !important; width: 100% !important; }",
			"table { width: 100% !important; max-width: 100% !important; table-layout: auto !important; border-collapse: collapse !important; }",
			"table th, table td { border: 1px solid #adb5bd !important; padding: 2mm 3mm !important; text-align: center !important; vertical-align: middle; white-space: normal !important; word-break: break-word; }",
			"table thead th { background: #0d6efd !important; color: #fff !important; }",
			"thead { display: table-header-group; }",
			"tfoot { display: table-footer-group; }",
			"tr { page-break-inside: avoid; break-inside: avoid; }",
			"th, td { white-space: normal !important; overflow: visible !important; word-break: break-word; overflow-wrap: anywhere; }",
		].join("\n");
		const style = win.document.createElement("style");
		style.appendChild(win.document.createTextNode(css));
		win.document.head.appendChild(style);
	};

	// Unified JSON API fetch. Normalizes CSRF, JSON parsing, and non-OK
	// responses into Error objects carrying the server's human-readable
	// message (utils/error_messages.py) or a localized status fallback.
	window.apiFetch = async (url, options = {}) => {
		const opts = {
			credentials: "same-origin",
			...options,
			headers: {
				Accept: "application/json",
				"X-CSRFToken": document.querySelector('meta[name="csrf-token"]')?.content || "",
				...(options.body ? { "Content-Type": "application/json" } : {}),
				...(options.headers || {}),
			},
		};
		let resp;
		try {
			resp = await fetch(url, opts);
		} catch {
			throw new Error(window.t("connection_error"));
		}
		const data = await resp.json().catch(() => ({}));
		if (!resp.ok) {
			const fallback = {
				400: window.t("bad_request"),
				401: window.t("session_expired"),
				403: window.t("permission_denied"),
				404: window.t("not_found"),
				409: window.t("conflict"),
				419: window.t("form_expired"),
				429: window.t("too_many_requests"),
				500: window.t("server_error"),
			};
			throw new Error(
				data.error ||
					data.message ||
					fallback[resp.status] ||
					`${window.t("unexpected_error")} (${resp.status})`,
			);
		}
		return data;
	};

	// Systemic safety net: any async failure a caller forgot to catch becomes
	// a localized toast instead of a silent console-only rejection.
	window.addEventListener("unhandledrejection", (event) => {
		console.error("Unhandled async error:", event.reason);
		const message =
			event.reason instanceof TypeError
				? window.t("connection_error")
				: event.reason?.message || window.t("unexpected_error");
		if (typeof window.notify?.show === "function") {
			window.notify.show({ type: "error", message });
			return;
		}
		// When SweetAlert2 is already available, use its toast (the long-standing
		// fallback). Older pages load it eagerly; newer ones may not load it at all.
		const swal = window.Swal || globalThis.Swal;
		if (typeof swal?.fire === "function") {
			swal.fire({
				toast: true,
				position: "top-end",
				icon: "error",
				title: window.t("system_alert"),
				text: message,
				showConfirmButton: false,
				timer: 8000,
			});
			return;
		}
		// Swal-free fallback: never depend on a lazily loaded library to report
		// an async failure.
		const toast = document.createElement("div");
		toast.setAttribute("role", "alert");
		toast.textContent = message;
		toast.style.cssText =
			"position:fixed;top:20px;inset-inline-end:20px;z-index:20000;background:#dc3545;color:#fff;padding:12px 18px;border-radius:8px;max-width:360px;direction:inherit;";
		document.body.appendChild(toast);
		setTimeout(() => toast.remove(), 8000);
	});

	// Expose key functions for testability
	window.showNotification = showNotification;
	window.showSystemAlert = showSystemAlert;
	window.saveFormData = saveFormData;
	window.performSearch = performSearch;
})(jQuery);
