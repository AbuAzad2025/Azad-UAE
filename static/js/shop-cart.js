(() => {
	let CSRF_TOKEN = "";
	let SLUG = "";

	// Shop API endpoints return utils.api_response envelopes: the payload lives
	// under `data`, while messages/success stay at the top level. Older
	// endpoints returned a flat object. Accept both without changing callers.
	function payload(response) {
		let value = response || {};
		// Some endpoints wrap twice (success_response -> data -> data). Unwrap
		// both while leaving flat legacy responses untouched.
		for (let i = 0; i < 2; i += 1) {
			if (
				value &&
				typeof value === "object" &&
				value.data &&
				typeof value.data === "object" &&
				!Array.isArray(value.data)
			) {
				value = value.data;
			} else {
				break;
			}
		}
		return value;
	}

	function cartCount(response) {
		const data = payload(response);
		const value = data.cart_count ?? data.count ?? 0;
		return parseInt(value, 10) || 0;
	}

	function showToast(message, type) {
		const colors = {
			success: "#007A3D",
			danger: "#CE1126",
			warning: "#D4AF37",
		};
		const bg = colors[type] || "#333";
		const toast = document.createElement("div");
		toast.textContent = message;
		toast.style.cssText =
			"position:fixed;bottom:24px;right:24px;z-index:9999;background:" +
			bg +
			";color:#fff;padding:12px 20px;border-radius:12px;font-weight:600;font-size:0.9rem;box-shadow:0 8px 32px rgba(0,0,0,0.2);opacity:0;transform:translateY(16px);transition:opacity 0.3s,transform 0.3s;max-width:360px;direction:ltr";
		document.body.appendChild(toast);
		requestAnimationFrame(() => {
			toast.style.opacity = "1";
			toast.style.transform = "translateY(0)";
		});
		setTimeout(() => {
			toast.style.opacity = "0";
			toast.style.transform = "translateY(16px)";
			setTimeout(() => {
				toast.remove();
			}, 300);
		}, 4000);
	}

	function apiPost(path, data) {
		return fetch(`/s/${SLUG}${path}`, {
			method: "POST",
			headers: {
				"Content-Type": "application/json",
				"X-Requested-With": "XMLHttpRequest",
				"X-CSRFToken": CSRF_TOKEN,
			},
			body: JSON.stringify(data),
		}).then((r) => r.json());
	}

	// Cart endpoints read request.form server-side — post urlencoded fields.
	function apiPostForm(path, data) {
		const params = new URLSearchParams();
		Object.keys(data || {}).forEach((k) => {
			params.append(k, data[k]);
		});
		return fetch(`/s/${SLUG}${path}`, {
			method: "POST",
			headers: {
				"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
				"X-Requested-With": "XMLHttpRequest",
				"X-CSRFToken": CSRF_TOKEN,
			},
			body: params.toString(),
		}).then((r) => r.json());
	}

	function apiGet(path) {
		return fetch(`/s/${SLUG}${path}`, {
			headers: { "X-Requested-With": "XMLHttpRequest" },
		}).then((r) => r.json());
	}

	let addToCart = (productId, quantity) => {
		quantity = quantity || 1;
		return apiPostForm("/cart/add", {
			product_id: productId,
			quantity: quantity,
		}).then((data) => {
			if (data.success) {
				updateCartBadge(cartCount(data));
				showToast(data.message || "Added to cart", "success");
			} else {
				showToast(data.message || "Error adding to cart", "danger");
			}
			return data;
		});
	};

	function removeFromCart(productId) {
		return apiPostForm(`/cart/remove/${productId}`, {}).then((data) => {
			if (data.success) {
				updateCartBadge(cartCount(data));
				showToast("Removed from cart", "success");
			} else {
				showToast("Error removing item", "danger");
			}
			return data;
		});
	}

	function updateCart(updates) {
		return apiPostForm("/cart/update", updates).then((data) => {
			if (data.success) {
				updateCartBadge(cartCount(data));
			}
			return data;
		});
	}

	function updateCartBadge(count) {
		const badges = document.querySelectorAll(".ps-cart-badge");
		badges.forEach((el) => {
			if (count > 0) {
				el.textContent = count;
				el.style.display = "inline";
			} else {
				el.style.display = "none";
			}
		});
		const counts = document.querySelectorAll(".ps-cart-count");
		counts.forEach((el) => {
			el.textContent = count;
		});
	}

	function refreshCartBadge() {
		apiGet("/cart/count").then((data) => {
			updateCartBadge(cartCount(data));
		});
	}

	function setupAddToCartButtons() {
		document.addEventListener("submit", (e) => {
			const form = e.target;
			if (!form.hasAttribute("data-ajax-cart")) return;
			e.preventDefault();
			const productId = form.querySelector('[name="product_id"]');
			const qty = form.querySelector('[name="quantity"]');
			if (productId) void addToCart(parseInt(productId.value, 10), parseFloat(qty?.value || 1));
		});
	}

	function setupRemoveButtons() {
		document.addEventListener("click", (e) => {
			const btn = e.target.closest("[data-ajax-remove]");
			if (!btn) return;
			e.preventDefault();
			const productId = btn.getAttribute("data-product-id");
			if (productId) void removeFromCart(parseInt(productId, 10));
		});
	}

	function wishlistToggle(productId) {
		const btn = document.querySelector(`[data-wishlist-toggle][data-product-id="${productId}"]`);
		const isOn = btn?.querySelector(".fas.fa-heart");
		const path = isOn ? `/wishlist/remove/${productId}` : `/wishlist/add/${productId}`;
		return apiPost(path, { product_id: productId }).then((data) => {
			if (data.success) {
				if (data.wishlisted) {
					if (btn) btn.innerHTML = '<i class="fas fa-heart"></i>';
					showToast("Added to wishlist", "success");
				} else {
					if (btn) btn.innerHTML = '<i class="far fa-heart"></i>';
					showToast("Removed from wishlist", "success");
				}
			}
			return data;
		});
	}

	function setupWishlistToggle() {
		document.addEventListener("click", (e) => {
			const btn = e.target.closest("[data-wishlist-toggle]");
			if (!btn) return;
			e.preventDefault();
			const productId = btn.getAttribute("data-product-id");
			if (productId) void wishlistToggle(parseInt(productId, 10));
		});
	}

	function setupAutoUpdateCart() {
		const form = document.getElementById("cart-update-form");
		if (!form) return;
		form.addEventListener("change", (e) => {
			if (e.target.name && e.target.name.indexOf("qty_") === 0) {
				const data = {};
				const fData = new FormData(form);
				fData.forEach((v, k) => {
					data[k] = v;
				});
				updateCart(data).then((res) => {
					const details = payload(res);
					if (res.success && details.subtotal !== undefined) {
						const totalEl = document.querySelector(".ps-summary-row.total span:last-child");
						if (totalEl) {
							totalEl.textContent = `${parseFloat(details.subtotal).toFixed(2)} ${details.currency || window._CURRENCY_SYMBOL || "₪"}`;
						}
					}
				});
			}
		});
	}

	function init() {
		const meta = document.querySelector('meta[name="csrf-token"]');
		if (meta) CSRF_TOKEN = meta.getAttribute("content");
		const body = document.body;
		SLUG = body.getAttribute("data-store-slug") || "";
		if (!SLUG) return;
		setupAddToCartButtons();
		setupRemoveButtons();
		setupWishlistToggle();
		setupAutoUpdateCart();
		refreshCartBadge();
	}

	if (document.readyState === "loading") {
		document.addEventListener("DOMContentLoaded", init);
	} else {
		init();
	}

	// noinspection JSUnusedGlobalSymbols
	window.ShopCart = {
		addToCart: addToCart,
		removeFromCart: removeFromCart,
		wishlistToggle: wishlistToggle,
		updateCart: updateCart,
		refreshCartBadge: refreshCartBadge,
		showToast: showToast,
		updateCartBadge: updateCartBadge,
		openCartDrawer: openCartDrawer,
		closeCartDrawer: closeCartDrawer,
		refreshCartDrawer: refreshCartDrawer,
	};

	// ── Cart Drawer ──
	let drawerLastFocused = null;

	function openCartDrawer() {
		const overlay = document.getElementById("psCartOverlay");
		const drawer = document.getElementById("psCartDrawer");
		if (!overlay || !drawer) return;
		drawerLastFocused = document.activeElement;
		overlay.classList.add("open");
		drawer.classList.add("open");
		overlay.setAttribute("aria-hidden", "false");
		drawer.setAttribute("aria-hidden", "false");
		document.body.style.overflow = "hidden";
		const close = drawer.querySelector("[data-cart-close]");
		if (close) close.focus();
		void refreshCartDrawer();
	}

	function closeCartDrawer() {
		const overlay = document.getElementById("psCartOverlay");
		const drawer = document.getElementById("psCartDrawer");
		if (!overlay || !drawer || drawer.getAttribute("aria-hidden") === "true") return;
		overlay.classList.remove("open");
		drawer.classList.remove("open");
		overlay.setAttribute("aria-hidden", "true");
		drawer.setAttribute("aria-hidden", "true");
		document.body.style.overflow = "";
		if (drawerLastFocused && typeof drawerLastFocused.focus === "function") {
			drawerLastFocused.focus();
		}
		drawerLastFocused = null;
	}

	function trapDrawerFocus(e) {
		const drawer = document.getElementById("psCartDrawer");
		if (!drawer || drawer.getAttribute("aria-hidden") === "true") return;
		const items = Array.from(
			drawer.querySelectorAll(
				'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
			),
		).filter((el) => el.offsetParent !== null);
		if (!items.length) return;
		const first = items[0];
		const last = items[items.length - 1];
		if (e.shiftKey && document.activeElement === first) {
			e.preventDefault();
			last.focus();
		} else if (!e.shiftKey && document.activeElement === last) {
			e.preventDefault();
			first.focus();
		}
	}

	function refreshCartDrawer() {
		const body = document.getElementById("psCartDrawerBody");
		const footer = document.getElementById("psCartDrawerFooter");
		const _totalEl = document.getElementById("psCartDrawerTotal");
		if (!body) return;

		body.innerHTML =
			'<div class="ps-cart-drawer-loading"><i class="fas fa-spinner fa-spin"></i></div>';
		if (footer) footer.style.display = "none";

		// The cart page renders one .ps-line-item per line. Fetch it once and
		// parse that markup — there is no separate cart-contents JSON endpoint.
		return fetch(`/s/${SLUG}/cart`, {
			headers: { "X-Requested-With": "XMLHttpRequest" },
		})
			.then((r) => r.text())
			.then((html) => {
				const parser = new DOMParser();
				const doc = parser.parseFromString(html, "text/html");
				// Both the current cart markup (.ps-line-item) and the older
				// storefront markup (.ps-cart-item-row) are still in the wild.
				const rows = doc.querySelectorAll(".ps-line-item, .ps-cart-item-row");
				const items = [];
				rows.forEach((row) => {
					const qtyInput = row.querySelector(
						"input.qty-input, input[name^='qty_'], input[name^='quantity']",
					);
					const pid =
						(qtyInput && qtyInput.getAttribute("data-product-id")) ||
						row.getAttribute("data-product-id") ||
						row.querySelector("[data-product-id]")?.getAttribute("data-product-id");
					const name =
						row.querySelector(".ps-card-body strong, strong, .ps-cart-item-name");
					const price = row.querySelector(".ps-price, .ps-cart-item-price");
					items.push({
						pid: pid,
						name: name ? name.textContent.trim() : "",
						price: price ? price.textContent.trim() : "",
						qty: qtyInput ? qtyInput.value : 1,
					});
				});
				renderCartDrawerItems(items, doc);
			})
			.catch(() => {
				body.innerHTML =
					'<div class="ps-cart-drawer-empty"><i class="fas fa-shopping-basket"></i><p>' +
					(window._EMPTY_CART_TEXT || "Unable to load cart") +
					"</p></div>";
			});
	}

	function renderCartDrawerItems(items, _doc) {
		const body = document.getElementById("psCartDrawerBody");
		const footer = document.getElementById("psCartDrawerFooter");
		const totalEl = document.getElementById("psCartDrawerTotal");
		if (!body) return;

		if (!items || items.length === 0) {
			body.innerHTML =
				'<div class="ps-cart-drawer-empty"><i class="fas fa-shopping-basket"></i><p>' +
				(window._EMPTY_CART_TEXT || "Cart is empty") +
				"</p></div>";
			if (footer) footer.style.display = "none";
			return;
		}

		let html = "";
		let total = 0;
		const _esc = (v) =>
			String(v == null ? "" : v)
				.replace(/&/g, "&amp;")
				.replace(/</g, "&lt;")
				.replace(/>/g, "&gt;")
				.replace(/"/g, "&quot;")
				.replace(/'/g, "&#39;");
		items.forEach((item) => {
			const priceNum = parseFloat(item.price.replace(/[^0-9.]/g, "")) || 0;
			const qty = parseFloat(item.qty) || 1;
			total += priceNum * qty;
			html +=
				'<div class="ps-cart-item" data-product-id="' +
				_esc(item.pid) +
				'">' +
				'<button class="ps-cart-item-remove" data-cart-remove="' +
				_esc(item.pid) +
				'"><i class="fas fa-times"></i></button>' +
				'<div class="ps-cart-item-info">' +
				'<div class="ps-cart-item-name">' +
				_esc(item.name) +
				"</div>" +
				'<div class="ps-cart-item-price">' +
				_esc(item.price) +
				"</div>" +
				'<div class="ps-cart-item-qty">' +
				'<button data-cart-dec="' +
				_esc(item.pid) +
				'">−</button>' +
				"<span>" +
				_esc(qty) +
				"</span>" +
				'<button data-cart-inc="' +
				_esc(item.pid) +
				'">+</button>' +
				"</div></div></div>";
		});
		body.innerHTML = html;
		if (totalEl) totalEl.textContent = total.toFixed(2);
		if (footer) footer.style.display = "block";

		// Wire up drawer item buttons
		body.querySelectorAll("[data-cart-remove]").forEach((btn) => {
			btn.addEventListener("click", function () {
				const pid = this.getAttribute("data-cart-remove");
				const itemEl = this.closest(".ps-cart-item");
				if (itemEl) itemEl.classList.add("removing");
				removeFromCart(parseInt(pid, 10)).then(() => {
					refreshCartDrawer();
				});
			});
		});
		body.querySelectorAll("[data-cart-inc]").forEach((btn) => {
			btn.addEventListener("click", function () {
				const pid = parseInt(this.getAttribute("data-cart-inc"), 10);
				const updates = {};
				updates[`qty_${pid}`] = (parseFloat(this.previousElementSibling.textContent) || 1) + 1;
				updateCart(updates).then(() => {
					refreshCartDrawer();
				});
			});
		});
		body.querySelectorAll("[data-cart-dec]").forEach((btn) => {
			btn.addEventListener("click", function () {
				const pid = parseInt(this.getAttribute("data-cart-dec"), 10);
				const qtyEl = this.nextElementSibling;
				const newQty = (parseFloat(qtyEl.textContent) || 1) - 1;
				const updates = {};
				updates[`qty_${pid}`] = newQty;
				updateCart(updates).then(() => {
					refreshCartDrawer();
				});
			});
		});
	}

	// Hook into addToCart to open drawer
	const _origAddToCart = addToCart;
	addToCart = (productId, quantity) =>
		_origAddToCart(productId, quantity).then((data) => {
			if (data.success) openCartDrawer();
			return data;
		});
	// Re-export overridden function
	window.ShopCart.addToCart = addToCart;

	// Wire up drawer open/close buttons
	document.addEventListener("click", (e) => {
		if (e.target.closest("[data-cart-close]")) {
			e.preventDefault();
			closeCartDrawer();
		}
		if (e.target.closest(".ps-cart-link")) {
			e.preventDefault();
			openCartDrawer();
		}
		const quickAdd = e.target.closest("[data-quick-add]");
		if (quickAdd) {
			e.preventDefault();
			const pid = parseInt(quickAdd.getAttribute("data-product-id"), 10);
			if (pid) void addToCart(pid, 1);
		}
	});
	document.addEventListener("keydown", (e) => {
		if (e.key === "Escape") closeCartDrawer();
		if (e.key === "Tab") trapDrawerFocus(e);
	});
})();
