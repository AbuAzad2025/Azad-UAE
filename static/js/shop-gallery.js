(() => {
	const gallery = document.querySelector(".ps-product-gallery");
	if (!gallery) return;
	const mainImg = gallery.querySelector(".ps-gallery-main img") || gallery.querySelector("img");
	if (!mainImg) return;

	let zoomed = false;
	gallery.setAttribute("tabindex", "0");
	gallery.setAttribute("role", "button");
	const zoomLabel = typeof window.t === "function" ? window.t("zoom_image") : "Zoom image";
	gallery.setAttribute(
		"aria-label",
		zoomLabel && zoomLabel !== "zoom_image" ? zoomLabel : "Zoom image",
	);
	gallery.setAttribute("aria-pressed", "false");

	function setZoom(next, x, y) {
		zoomed = next;
		mainImg.style.transformOrigin =
			typeof x === "number" && typeof y === "number" ? `${x}% ${y}%` : "center center";
		mainImg.style.transform = zoomed ? "scale(2)" : "scale(1)";
		gallery.setAttribute("aria-pressed", zoomed ? "true" : "false");
	}

	function point(clientX, clientY) {
		const rect = gallery.getBoundingClientRect();
		if (!rect.width || !rect.height) return {};
		return {
			x: ((clientX - rect.left) / rect.width) * 100,
			y: ((clientY - rect.top) / rect.height) * 100,
		};
	}

	gallery.addEventListener("mousemove", (e) => {
		// Hovering zooms and tracks the pointer (the original gallery contract);
		// keyboard/touch callers use setZoom directly below.
		const { x, y } = point(e.clientX, e.clientY);
		setZoom(true, x, y);
	});
	gallery.addEventListener("mouseleave", () => {
		setZoom(false);
	});
	gallery.addEventListener("click", (e) => {
		const { x, y } = point(e.clientX, e.clientY);
		setZoom(!zoomed, x, y);
	});
	gallery.addEventListener("keydown", (e) => {
		if (e.key === "Enter" || e.key === " ") {
			e.preventDefault();
			setZoom(!zoomed);
		} else if (e.key === "Escape" && zoomed) {
			e.preventDefault();
			setZoom(false);
		}
	});
	gallery.addEventListener(
		"touchstart",
		(e) => {
			const touch = e.touches[0];
			if (!touch) return;
			const { x, y } = point(touch.clientX, touch.clientY);
			setZoom(true, x, y);
		},
		{ passive: true },
	);
	gallery.addEventListener(
		"touchmove",
		(e) => {
			const touch = e.touches[0];
			if (!touch) return;
			const { x, y } = point(touch.clientX, touch.clientY);
			setZoom(true, x, y);
		},
		{ passive: true },
	);
	gallery.addEventListener("touchend", () => setZoom(false), { passive: true });
})();
