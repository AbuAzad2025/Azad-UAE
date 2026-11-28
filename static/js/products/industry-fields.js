(() => {
	const INDUSTRY_SELECT = "#product_industry";
	const CONTAINER = "#industryFieldsContainer";
	const API_URL = "/api/industry-fields";
	const t = (key, ar) => {
		if (typeof window.t === "function") {
			const translated = window.t(key);
			if (translated && translated !== key) return translated;
		}
		const lang = (window.I18N_LANG || document.documentElement.lang || "ar").split("-")[0];
		return lang === "en" ? key : ar || key;
	};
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
	function loadFields(industryCode) {
		const container = document.querySelector(CONTAINER);
		if (!container) return;
		container.innerHTML =
			'<div class="text-muted small" role="status"><i class="fas fa-spinner fa-spin" aria-hidden="true"></i> ' +
			t("loading", "جاري التحميل...") +
			"</div>";
		fetch(`${API_URL}?industry=${encodeURIComponent(industryCode)}`, {
			headers: { Accept: "application/json" },
		})
			.then((r) => r.json())
			.then((data) => {
				if (!data.fields || data.fields.length === 0) {
					container.innerHTML = "";
					return;
				}
				let html =
					'<hr><h5 class="text-info"><i class="fas fa-cogs" aria-hidden="true"></i> ' +
					t("Additional_Fields", "حقول إضافية") +
					" (" +
					esc(data.industry) +
					')</h5><div class="row">';
				data.fields.forEach((f) => {
					const label =
						(document.dir === "rtl" ? f.field_name_ar : f.field_name_en) || f.field_code;
					const requiredAttr = f.is_required ? " required" : "";
					const reqStar = f.is_required ? ' <span class="text-danger">*</span>' : "";
					const code = esc(f.field_code);
					html += '<div class="col-md-6 col-lg-4">';
					html += '<div class="form-group">';
					const fieldId = `industry_field_${code}`;
					html +=
						'<label for="' +
						fieldId +
						'"><i class="fas fa-sliders-h text-muted" aria-hidden="true"></i> ' +
						esc(label) +
						reqStar +
						"</label>";
					if (f.field_type === "textarea") {
						html +=
							'<textarea id="' +
							fieldId +
							'" name="extra_' +
							code +
							'" class="form-control" rows="2"' +
							requiredAttr +
							"></textarea>";
					} else if (f.field_type === "select" && f.field_options) {
						html += `<select id="${fieldId}" name="extra_${code}" class="form-control"${requiredAttr}>`;
						html += '<option value="">-- ' + t("Choose", "اختر") + ' --</option>';
						f.field_options.split(",").forEach((opt) => {
							const o = opt.trim();
							html += `<option value="${esc(o)}">${esc(o)}</option>`;
						});
						html += "</select>";
					} else if (f.field_type === "number") {
						html +=
							'<input type="number" id="' +
							fieldId +
							'" name="extra_' +
							code +
							'" class="form-control" step="0.01"' +
							requiredAttr +
							">";
					} else if (f.field_type === "date") {
						html +=
							'<input type="date" id="' +
							fieldId +
							'" name="extra_' +
							code +
							'" class="form-control"' +
							requiredAttr +
							">";
					} else {
						html +=
							'<input type="text" id="' +
							fieldId +
							'" name="extra_' +
							code +
							'" class="form-control"' +
							requiredAttr +
							">";
					}
					html += "</div></div>";
				});
				html += "</div>";
				container.innerHTML = html;
			})
			.catch(() => {
				container.innerHTML = "";
			});
	}
	function init() {
		const select = document.querySelector(INDUSTRY_SELECT);
		if (!select) return;
		select.addEventListener("change", function () {
			loadFields(this.value);
		});
		if (select.value && select.value !== "general") {
			loadFields(select.value);
		}
	}
	if (document.readyState === "loading") {
		document.addEventListener("DOMContentLoaded", init);
	} else {
		init();
	}
})();
