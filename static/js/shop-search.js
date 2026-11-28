(() => {
	const input = document.querySelector('input[name="q"][data-search-autocomplete]');
	if (!input) return;

	const form = input.closest("form");
	const resultsWrap = document.querySelector(".ps-autocomplete-results");
	if (!resultsWrap) return;

	const slug = document.body.getAttribute("data-store-slug");
	if (!slug) return;

	let timer = null;
	let activeIndex = -1;

	function closeDropdown() {
		resultsWrap.style.display = "none";
		resultsWrap.innerHTML = "";
		activeIndex = -1;
		input.setAttribute("aria-expanded", "false");
		input.removeAttribute("aria-activedescendant");
	}

	function renderResults(data) {
		resultsWrap.innerHTML = "";
		activeIndex = -1;
		if (!data.results || data.results.length === 0) {
			resultsWrap.style.display = "none";
			return;
		}
		const list = document.createElement("div");
		list.setAttribute("role", "listbox");
		data.results.forEach((item, i) => {
			const safeUrl = safeItemUrl(item.url);
			const a = document.createElement("a");
			a.href = safeUrl;
			a.setAttribute("role", "option");
			a.setAttribute("data-index", i);
			a.id = `ps-autocomplete-option-${i}`;
			a.className = "ps-autocomplete-item";
			let html = "";
			if (item.image) {
				const safeImg = safeItemUrl(item.image);
				html +=
					'<span class="ps-ac-img"><img src="' +
					escapeHtml(safeImg) +
					'" alt="" loading="lazy"></span>';
			}
			html +=
				'<span class="ps-ac-info"><span class="ps-ac-name">' +
				escapeHtml(item.name) +
				'</span><span class="ps-ac-price">' +
				(parseFloat(item.price) || 0).toFixed(2) +
				(item.currency ? ` ${escapeHtml(item.currency)}` : "") +
				"</span></span>";
			a.innerHTML = html;
			a.addEventListener("click", (e) => {
				e.preventDefault();
				window.location.href = safeUrl;
			});
			list.appendChild(a);
		});
		resultsWrap.appendChild(list);
		resultsWrap.style.display = "block";
		input.setAttribute("aria-expanded", "true");
	}

	function escapeHtml(str) {
		if (window.AzadUtils && typeof window.AzadUtils.escapeHtml === "function") {
			return window.AzadUtils.escapeHtml(str);
		}
		const div = document.createElement("div");
		div.appendChild(document.createTextNode(str));
		return div.innerHTML;
	}

	function safeItemUrl(url) {
		if (window.AzadUtils && typeof window.AzadUtils.safeRedirectUrl === "function") {
			return window.AzadUtils.safeRedirectUrl(url) || "#";
		}
		if (url == null) return "#";
		const raw = String(url).trim();
		if (raw.startsWith("/") && !raw.startsWith("//")) return raw;
		try {
			const parsed = new URL(raw, window.location.origin);
			if (parsed.origin === window.location.origin) {
				return parsed.pathname + parsed.search + parsed.hash;
			}
		} catch (_e) {
			return "#";
		}
		return "#";
	}

	function doSearch(query) {
		if (query.length < 2) {
			closeDropdown();
			return;
		}
		const url = `/s/${encodeURIComponent(slug)}/api/search?q=${encodeURIComponent(query)}`;
		fetch(url)
			.then((r) => r.json())
			.then((data) => {
				renderResults(data);
			})
			.catch(() => {
				closeDropdown();
			});
	}

	input.addEventListener("input", () => {
		const val = input.value.trim();
		clearTimeout(timer);
		timer = setTimeout(() => {
			doSearch(val);
		}, 300);
	});

	input.addEventListener("keydown", (e) => {
		const items = resultsWrap.querySelectorAll(".ps-autocomplete-item");
		if (e.key === "Escape") {
			closeDropdown();
			input.blur();
			return;
		}
		if (e.key === "ArrowDown") {
			e.preventDefault();
			activeIndex = Math.min(activeIndex + 1, items.length - 1);
			setActive(items);
			return;
		}
		if (e.key === "ArrowUp") {
			e.preventDefault();
			activeIndex = Math.max(activeIndex - 1, 0);
			setActive(items);
			return;
		}
		if (e.key === "Enter" && activeIndex >= 0 && items[activeIndex]) {
			e.preventDefault();
			const href = safeItemUrl(items[activeIndex].getAttribute("href") || items[activeIndex].href);
			if (href && href !== "#") window.location.href = href;
		}
	});

	function setActive(items) {
		items.forEach((el, i) => {
			if (i === activeIndex) {
				el.classList.add("ps-ac-active");
				el.setAttribute("aria-selected", "true");
				input.setAttribute("aria-activedescendant", el.id);
			} else {
				el.classList.remove("ps-ac-active");
				el.setAttribute("aria-selected", "false");
			}
		});
	}

	document.addEventListener("click", (e) => {
		if (!form.contains(e.target)) {
			closeDropdown();
		}
	});
})();
