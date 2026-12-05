import {
	baseCurrency,
	csrf,
	currencySymbolFor,
	currentRate,
	esc,
	fmt,
	newCartKey,
	priceForCurrency,
	pricesIncludeVatMeta,
	qs,
	selectedCurrency,
	state,
	toNum,
} from "./core.js";

const HOLD_KEY = "pos_held_carts";

const updateCartPrices = async () => {
	state.cart.forEach((it) => {
		if (!Number.isFinite(Number(it.basePrice))) {
			it.basePrice = it.price;
		}
		it.price = priceForCurrency(it.basePrice);
	});
	await renderCart();
};

// The backend totals API prices lines in the tenant's base currency (the cart
// sends basePrice). Display them in the selected currency with the same
// conversion the line prices use, otherwise the band shows the base-currency
// number under the newly selected currency's symbol.
const convertTotal = (amount) => {
	const rate = currentRate();
	return selectedCurrency() !== baseCurrency && rate > 0
		? Number(amount || 0) / rate
		: Number(amount || 0);
};

const RATE_LABELS = {
	online: "أونلاين",
	cache: "أونلاين (مخزّن)",
	open_er_api: "أونلاين",
	forex_python: "أونلاين",
	user_input: "يدوي",
	user_manual: "يدوي",
	admin_manual: "يدوي (إدارة)",
	parity: "افتراضي",
	fallback_static: "احتياطي",
	needs_input: "مطلوب إدخال",
};

const markRateSource = (source, note = "") => {
	state.rateSource = source || "user_manual";
	const badge = qs("#exchangeRateSource");
	if (badge) {
		badge.dataset.source = state.rateSource;
		badge.textContent = RATE_LABELS[state.rateSource] || window.t("يدوي");
	}
	const noteEl = qs("#exchangeRateNote");
	if (noteEl) noteEl.textContent = note || "";
};

const loadRateForCurrency = async () => {
	const currency = selectedCurrency();
	if (currency === baseCurrency) {
		qs("#exchangeRate").value = "1";
		state.rateFetchedAt = null;
		markRateSource("parity", window.t("عملة الأساس — لا يحتاج تحويلاً"));
		await updateCartPrices();
		return;
	}
	try {
		const r = await fetch(
			`/api/currency-rate/${encodeURIComponent(currency)}/${encodeURIComponent(baseCurrency)}`,
		);
		const body = await r.json();
		// The accounting endpoint wraps its payload in `data`, but older callers
		// (and the browser-defect guards) use a flat {success, rate} shape. Accept
		// both so this change cannot break anyone reading the same endpoint.
		const d = body.data && body.data.rate !== undefined ? body.data : body;
		if (r.ok && body.success && d?.rate) {
			qs("#exchangeRate").value = Number(d.rate).toFixed(6);
			state.rateFetchedAt = d.fetched_at || null;
			const source = d.cached ? "cache" : d.source || "online";
			const age = Number(d.age_seconds || 0);
			markRateSource(
				source,
				age > 0
					? `${window.t("آخر جلب")}: ${age} ${window.t("ثانية")}`
					: window.t("تم الجلب من المزود"),
			);
		} else {
			markRateSource("needs_input", body.message || window.t("تعذر جلب السعر — أدخله يدوياً"));
		}
	} catch (_) {
		markRateSource("needs_input", window.t("تعذر جلب السعر — أدخله يدوياً"));
	}
	await updateCartPrices();
};

let recalcSeq = 0;
const recalc = async () => {
	// Rapid cart edits fire several totals requests. A slower, stale response
	// must never overwrite the newest totals (observed 7.50 instead of 46.50).
	const seq = ++recalcSeq;
	const taxRate = Math.max(0, Math.min(100, toNum(qs("#taxRate").value)));
	const shipping = Math.max(0, toNum(qs("#shippingCost").value));
	const discountAmount = Math.max(0, toNum(qs("#discountAmount").value));
	qs("#kpiSubtotal").textContent = fmt(0);
	qs("#kpiDiscount").textContent = fmt(0);
	qs("#kpiTotal").textContent = fmt(0);
	qs("#kpiCurrency").textContent = currencySymbolFor(selectedCurrency());
	if (state.cart.length > 0) {
		try {
			const r = await fetch("/sales/api/calculate-totals", {
				method: "POST",
				headers: {
					"Content-Type": "application/json",
					"X-CSRFToken": csrf,
				},
				credentials: "same-origin",
				body: JSON.stringify({
					lines: state.cart.map((it) => ({
						quantity: it.qty,
						product_id: it.id,
						// The totals API prices a line from `unit_price`; the POS
						// cart holds it as `basePrice` (display `price` is already
						// converted to the selected currency). Sending only the
						// product id made every line price 0, so the backend
						// skipped it and the KPIs stayed at 0.00.
						unit_price: it.basePrice ?? it.price,
					})),
					discount_amount: discountAmount,
					shipping_cost: shipping,
					tax_rate: taxRate,
					prices_include_vat: pricesIncludeVatMeta,
				}),
			});
			const response = await r.json();
			const data = response?.data ? response.data : response;
			if (response.success) {
				const exactTotals = {
					subtotal: data.subtotal,
					tax: data.tax_amount,
					shipping,
					discountAmount,
					taxRate,
					total: data.total,
					prices_include_vat: data.prices_include_vat,
				};
				if (seq !== recalcSeq) return exactTotals;
				qs("#kpiSubtotal").textContent = fmt(convertTotal(data.subtotal));
				qs("#kpiDiscount").textContent = fmt(convertTotal(data.discount));
				qs("#kpiTotal").textContent = fmt(convertTotal(data.total));
				qs("#kpiCurrency").textContent = currencySymbolFor(selectedCurrency());
				if (window.cfdBroadcast) cfdBroadcast.sendCart(state.cart, exactTotals);
				state.lastTotals = exactTotals;
				window.dispatchEvent(new CustomEvent("pos:totals", { detail: exactTotals }));
				const chg = qs("#kpiChange");
				if (chg)
					chg.textContent = fmt(
						Math.max(0, (toNum(qs("#paidAmount").value) || 0) - convertTotal(data.total)),
					);
				return exactTotals;
			}
		} catch (_) {}
	}
	const quickTotals = {
		subtotal: 0,
		tax: 0,
		shipping,
		discountAmount,
		taxRate,
		total: 0,
		prices_include_vat: pricesIncludeVatMeta,
	};
	if (seq !== recalcSeq) return quickTotals;
	if (window.cfdBroadcast) cfdBroadcast.sendCart(state.cart, quickTotals);
	state.lastTotals = quickTotals;
	window.dispatchEvent(new CustomEvent("pos:totals", { detail: quickTotals }));
	const chg = qs("#kpiChange");
	if (chg) chg.textContent = fmt(0);
	return quickTotals;
};

let upsellTimer = null;
const renderUpsellMessages = (container, prompts) => {
	if (!container) return;
	container.innerHTML = "";
	const list = Array.isArray(prompts) ? prompts : [];
	list.forEach((p) => {
		const div = document.createElement("div");
		div.className = "pos-upsell-item";
		div.textContent = p?.message || "";
		container.appendChild(div);
	});
	container.classList.toggle("d-none", list.length === 0);
};
const evaluateUpsell = async () => {
	const bar = qs("#upsellBar");
	if (!state.cart.length) {
		renderUpsellMessages(bar, []);
		return;
	}
	// Don't call a feature-gated endpoint the tenant doesn't have; it would
	// 403 and emit a console error. A disabled feature simply shows no upsells.
	let promotionsEnabled = true;
	try {
		const cfgEl = document.querySelector('meta[name="pos-config"]');
		const cfg = JSON.parse(cfgEl?.content || "{}");
		if (cfg.enable_pos_promotions === false) promotionsEnabled = false;
	} catch (_) {}
	if (!promotionsEnabled) {
		renderUpsellMessages(bar, []);
		return;
	}
	try {
		const r = await fetch("/pos/api/promotions/evaluate", {
			method: "POST",
			headers: {
				"Content-Type": "application/json",
				Accept: "application/json",
				"X-CSRFToken": csrf,
			},
			credentials: "same-origin",
			body: JSON.stringify({
				customer_id: state.customer?.id || null,
				lines: state.cart.map((it) => ({
					product_id: it.id,
					quantity: it.qty,
					unit_price: it.price,
					discount_percent: it.discountPercent,
				})),
			}),
		});
		const j = await r.json().catch(() => ({}));
		renderUpsellMessages(bar, r.ok && j.success ? j.upsell_prompts : []);
	} catch (_) {
		renderUpsellMessages(bar, []);
	}
};
const scheduleUpsellEval = () => {
	clearTimeout(upsellTimer);
	upsellTimer = setTimeout(() => {
		if (typeof document === "undefined") return;
		void evaluateUpsell();
	}, 400);
};

const renderCart = async () => {
	const body = qs("#cartBody");
	body.innerHTML = "";
	const cnt = qs("#cartCount");
	if (cnt) cnt.textContent = String(state.cart.length);
	if (!state.cart.length) {
		body.innerHTML =
			'<tr id="cartEmptyRow"><td colspan="9" class="text-center text-muted py-4">السلة فارغة — امسح الباركود أو اضغط F2 وابدأ البيع</td></tr>';
		await recalc();
		scheduleUpsellEval();
		return;
	}
	const sym = currencySymbolFor(selectedCurrency());
	state.cart.forEach((it, idx) => {
		const tr = document.createElement("tr");
		// ZERO FRONTEND CALC: backend provides exact total; no client-side lineTotal
		// (line total removed — see audit report /sales/api/calculate-totals)
		tr.innerHTML = `
                <td class="ci-idx">${idx + 1}</td>
                <td class="ci-item">
                    <span class="ci-name">${esc(it.name)}</span>
                    ${it.serial ? `<span class="ci-meta">SN: ${esc(it.serial)}</span>` : ""}
                </td>
                <td class="ci-barcode">${esc(it.barcode || "—")}</td>
                <td class="ci-sku">${esc(it.sku || "—")}</td>
                <td class="ci-qty-cell">
                    <div class="ci-inline">
                        <button class="pos-qty-btn" data-act="dec" data-i="${idx}" type="button" aria-label="نقص">−</button>
                        <input class="ci-qty" data-k="qty" data-i="${idx}" type="number" step="0.001" min="0.001" value="${it.qty}" aria-label="الكمية">
                        <button class="pos-qty-btn" data-act="inc" data-i="${idx}" type="button" aria-label="زد">+</button>
                    </div>
                </td>
                <td class="ci-price-cell">
                    <div class="ci-inline">
                        <input class="ci-price-in" data-k="price" data-i="${idx}" type="number" step="0.01" min="0" value="${it.price}" title="سعر" aria-label="السعر">
                        <span class="ci-price-unit">${sym}</span>
                    </div>
                </td>
                <td class="ci-disc-cell">
                    <div class="ci-inline">
                        <input class="ci-disc" data-k="disc" data-i="${idx}" type="number" step="0.01" min="0" max="100" value="${it.discountPercent}" title="خصم %" aria-label="خصم">
                        <span class="ci-disc-unit">%</span>
                    </div>
                </td>
                <td class="ci-line-total">${fmt(Number(it.qty) * Number(it.price) * (1 - Number(it.discountPercent || 0) / 100))} ${sym}</td>
                <td class="ci-del-cell">
                    <button class="ci-remove" data-k="del" data-i="${idx}" title="حذف" aria-label="حذف">✕</button>
                </td>
            `;
		body.appendChild(tr);
	});
	await recalc();
	scheduleUpsellEval();
};

const notify = (msg, level = "warning") => {
	window.dispatchEvent(new CustomEvent("pos:alert", { detail: { msg, level } }));
};

const pushLine = async (p, qty, serial) => {
	const existing = !serial ? state.cart.find((x) => x.id === p.id) : null;
	if (existing) {
		existing.qty = Number(existing.qty) + qty;
	} else {
		state.cart.push({
			id: p.id,
			name: p.name,
			sku: p.sku || "",
			barcode: p.barcode || "",
			qty: qty,
			basePrice: toNum(p.price),
			price: priceForCurrency(toNum(p.price)),
			discountPercent: 0,
			...(serial ? { serial } : {}),
		});
	}
	await renderCart();
};

const addToCart = async (p, qty = 1) => {
	state.idemKey = newCartKey();
	if (p.has_serial_number) {
		const serial = (window.prompt(`${window.t("أدخل الرقم التسلسلي")}: ${p.name}`) || "").trim();
		if (!serial) {
			notify(window.t("تم إلغاء الإضافة — الرقم التسلسلي مطلوب"), "warning");
			return false;
		}
		await pushLine(p, 1, serial);
		return true;
	}
	await pushLine(p, qty, null);
	return true;
};

const heldCount = () => {
	try {
		return JSON.parse(localStorage.getItem(HOLD_KEY) || "[]").length;
	} catch (_) {
		return 0;
	}
};

export {
	addToCart,
	evaluateUpsell,
	HOLD_KEY,
	heldCount,
	loadRateForCurrency,
	markRateSource,
	recalc,
	renderCart,
	renderUpsellMessages,
	scheduleUpsellEval,
	updateCartPrices,
};
