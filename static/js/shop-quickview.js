(() => {
	const modal = document.getElementById("ps-quick-view-modal");
	const body = document.getElementById("ps-quick-view-body");
	if (!modal || !body) return;
	const slug = document.body.getAttribute("data-store-slug");
	const closeBtn = modal.querySelector("[data-modal-close]");
	const overlay = modal.querySelector(".ps-modal-overlay");
	let lastFocused = null;
	const label = (key, fallback) =>
		typeof window.t === "function" ? window.t(key) || fallback : fallback;

	function focusableElements() {
		return Array.from(
			modal.querySelectorAll(
				'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
			),
		).filter((el) => el.offsetParent !== null || el === document.activeElement);
	}

	function openModal(productId) {
		lastFocused = document.activeElement;
		body.innerHTML =
			'<div class="ps-modal-loading"><i class="fas fa-spinner fa-spin"></i> ' +
			label("loading", "Loading...") +
			"</div>";
		modal.style.display = "flex";
		modal.setAttribute("aria-hidden", "false");
		modal.setAttribute("aria-modal", "true");
		document.body.style.overflow = "hidden";
		if (closeBtn) closeBtn.focus();
		fetch(`/s/${slug}/quick-view/${productId}`, {
			headers: { "X-Requested-With": "XMLHttpRequest" },
		})
			.then((r) => {
				if (!r.ok) throw new Error(r.statusText);
				return r.text();
			})
			.then((html) => {
				if (modal.getAttribute("aria-hidden") === "true") return;
				body.innerHTML = html;
				// The delegated handlers in shop-storefront.js / shop-cart.js also
				// cover this markup, but pages that load quick-view alone relied
				// on local handlers. Attach them (stopping propagation avoids a
				// double increment when both scripts are present) so both the
				// old and the new contract hold.
				body.querySelectorAll("[data-qty-minus], [data-qty-plus]").forEach((btn) => {
					btn.addEventListener("click", (e) => {
						e.stopPropagation();
						const input = btn.closest(".ps-qty-wrap")?.querySelector('input[type="number"]');
						if (!input) return;
						const step = parseFloat(input.step || "1") || 1;
						const min = parseFloat(input.min || "1") || 1;
						const max = parseFloat(input.max || "9999") || 9999;
						let value = parseFloat(input.value) || min;
						value = btn.hasAttribute("data-qty-minus")
							? Math.max(min, value - step)
							: Math.min(max, value + step);
						input.value = String(value);
						input.dispatchEvent(new Event("change", { bubbles: true }));
					});
				});
				body.querySelectorAll("[data-ajax-cart]").forEach((form) => {
					form.addEventListener("submit", (e) => {
						e.preventDefault();
						e.stopPropagation();
						if (!window.ShopCart || typeof window.ShopCart.addToCart !== "function") return;
						const productId = form.querySelector('[name="product_id"]')?.value;
						const quantity = form.querySelector('[name="quantity"]')?.value || 1;
						void window.ShopCart.addToCart(parseInt(productId, 10), parseFloat(quantity));
					});
				});
				const firstInput = body.querySelector('input[type="number"]');
				if (firstInput) firstInput.focus();
			})
			.catch(() => {
				body.innerHTML =
					'<div class="ps-modal-error" role="alert"><i class="fas fa-exclamation-circle"></i> ' +
					label("error", "Error") +
					"</div>";
			});
	}

	function closeModal() {
		if (modal.getAttribute("aria-hidden") === "true") return;
		modal.style.display = "none";
		modal.setAttribute("aria-hidden", "true");
		document.body.style.overflow = "";
		if (lastFocused && typeof lastFocused.focus === "function") lastFocused.focus();
		lastFocused = null;
	}

	if (closeBtn) closeBtn.addEventListener("click", closeModal);
	if (overlay) overlay.addEventListener("click", closeModal);
	document.addEventListener("keydown", (e) => {
		if (modal.getAttribute("aria-hidden") === "true") return;
		if (e.key === "Escape") {
			closeModal();
			return;
		}
		if (e.key !== "Tab") return;
		const items = focusableElements();
		if (!items.length) {
			e.preventDefault();
			modal.focus();
			return;
		}
		const first = items[0];
		const last = items[items.length - 1];
		if (e.shiftKey && document.activeElement === first) {
			e.preventDefault();
			last.focus();
		} else if (!e.shiftKey && document.activeElement === last) {
			e.preventDefault();
			first.focus();
		}
	});
	document.addEventListener("click", (e) => {
		const btn = e.target.closest("[data-quick-view]");
		if (!btn) return;
		e.preventDefault();
		const pid = btn.getAttribute("data-product-id");
		if (pid) openModal(parseInt(pid, 10));
	});
	window.ShopQuickView = { open: openModal, close: closeModal };
})();
