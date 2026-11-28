/* Transfer form: populate selectors, manage line rows and show stock feedback.
 * Exposes window.addLine / window.removeLine so the shared CSP-safe delegated
 * [data-line-action] handler in base.html can drive the buttons.
 */
(() => {
	const t = (key, ar) => {
		if (typeof window.t === "function") {
			const translated = window.t(key);
			if (translated && translated !== key) return translated;
		}
		const lang = (window.I18N_LANG || document.documentElement.lang || "ar").split("-")[0];
		return lang === "en" ? key : ar || key;
	};
	const lines = document.getElementById("lines-container");
	if (!lines) return;
	const form = lines.closest("form");
	const status = document.getElementById("transferFormStatus");

	function report(message) {
		if (!status) return;
		status.textContent = message || "";
		status.classList.toggle("d-none", !message);
	}

	let nextIndex = 0;

	async function fillSelect(select, url, label) {
		if (!select) return;
		try {
			const res = await fetch(url, {
				credentials: "same-origin",
				headers: { Accept: "application/json" },
			});
			if (!res.ok) throw new Error(`HTTP ${res.status}`);
			const body = await res.json();
			const rows = (body && body.data && body.data.results) || (body && body.data) || [];
			rows.forEach((row) => {
				const option = document.createElement("option");
				option.value = String(row.id);
				option.textContent = row.name || row.text || label;
				select.appendChild(option);
			});
		} catch (error) {
			report(t("Unable to load options", "تعذر تحميل الخيارات"));
		}
	}

	fillSelect(
		document.getElementById("f_from_warehouse_id"),
		"/api/warehouses",
		t("Select", "اختر"),
	);
	fillSelect(document.getElementById("f_to_warehouse_id"), "/api/warehouses", t("Select", "اختر"));

	async function showAvailability(row) {
		const select = row.querySelector(".product-select");
		const qty = row.querySelector('input[type="number"]');
		const hint = row.querySelector(".transfer-availability");
		if (!select || !hint) return;
		const pid = parseInt(select.value, 10);
		if (!pid) {
			hint.textContent = "";
			return;
		}
		const from = document.getElementById("f_from_warehouse_id");
		const query = from && from.value ? `?warehouse_id=${encodeURIComponent(from.value)}` : "";
		hint.textContent = t("Loading stock", "جاري تحميل المخزون");
		try {
			const res = await fetch(`/api/products/${pid}/info${query}`, {
				credentials: "same-origin",
				headers: { Accept: "application/json" },
			});
			if (!res.ok) throw new Error(`HTTP ${res.status}`);
			const body = await res.json();
			const stock = body && body.data ? Number(body.data.stock) || 0 : 0;
			const requested = Number(qty && qty.value) || 0;
			hint.textContent = `${t("Available", "المتوفر")}: ${stock}`;
			hint.classList.toggle("text-danger", requested > stock);
			hint.setAttribute("role", requested > stock ? "alert" : "status");
		} catch (error) {
			hint.textContent = t("Unable to load stock", "تعذر تحميل المخزون");
			hint.classList.add("text-danger");
			hint.setAttribute("role", "alert");
		}
	}

	const makeRow = (index) => {
		const row = document.createElement("div");
		row.className = "row g-2 mb-2 transfer-line";
		row.dataset.index = String(index);
		const fields = [
			["product_id", "select"],
			["quantity", "number"],
			["notes", "text"],
		];
		const labels = {
			product_id: t("Product", "المنتج"),
			quantity: t("Quantity", "الكمية"),
			notes: t("Notes", "ملاحظات"),
		};
		fields.forEach(([field, type]) => {
			const col = document.createElement("div");
			col.className = type === "text" ? "col-md-6" : "col-md-3";
			const input =
				type === "select" ? document.createElement("select") : document.createElement("input");
			input.name = `lines-${index}-${field}`;
			input.id = `lines_${index}_${field}`;
			input.required = field !== "notes";
			input.setAttribute("aria-label", labels[field]);
			if (type === "select") {
				input.className = "form-select product-select";
				const placeholder = document.createElement("option");
				placeholder.value = "";
				placeholder.textContent = t("Select", "اختر");
				input.appendChild(placeholder);
				input.addEventListener("change", () => void showAvailability(row));
				fillSelect(input, "/api/products", t("Select", "اختر"));
			} else {
				input.type = type;
				input.className = "form-control";
				if (type === "number") {
					input.min = "0.001";
					input.step = "0.001";
					input.value = "1";
					input.addEventListener("change", () => void showAvailability(row));
				}
			}
			col.appendChild(input);
			row.appendChild(col);
		});
		const hintCol = document.createElement("div");
		hintCol.className = "col-12";
		const hint = document.createElement("small");
		hint.className = "form-text text-muted transfer-availability";
		hint.setAttribute("role", "status");
		hintCol.appendChild(hint);
		row.appendChild(hintCol);
		const removeCol = document.createElement("div");
		removeCol.className = "col-md-3 d-flex align-items-end";
		const remove = document.createElement("button");
		remove.type = "button";
		remove.className = "btn btn-sm btn-danger";
		remove.textContent = t("Delete", "حذف");
		remove.setAttribute("aria-label", `${t("Delete", "حذف")} ${index + 1}`);
		remove.addEventListener("click", () => row.remove());
		removeCol.appendChild(remove);
		row.appendChild(removeCol);
		return row;
	};

	const emptyState = document.getElementById("transferEmptyState");

	function addLine() {
		const row = makeRow(nextIndex++);
		lines.appendChild(row);
		if (emptyState) emptyState.classList.add("d-none");
		return row;
	}

	function removeLine(index) {
		const row = lines.querySelector(`[data-index="${Number(index)}"]`);
		if (row) row.remove();
	}

	if (form) {
		form.addEventListener("submit", (e) => {
			if (!lines.querySelector(".transfer-line")) {
				e.preventDefault();
				report(t("Add at least one item", "أضف منتجاً واحداً على الأقل"));
			}
		});
	}
	["f_from_warehouse_id", "f_to_warehouse_id"].forEach((id) => {
		const select = document.getElementById(id);
		if (select) {
			select.addEventListener("change", () => {
				lines.querySelectorAll(".transfer-line").forEach((row) => void showAvailability(row));
			});
		}
	});

	window.addLine = addLine;
	window.removeLine = removeLine;
})();
