// Smooth scroll and scroll-reveal live in landing.html's inline bootstrap,
// where they target the card classes this page actually renders. Duplicating
// them here hid cards twice and bound two click handlers to every anchor.

const openBtn = document.getElementById("landingSidebarOpen");
const closeBtn = document.getElementById("landingSidebarClose");
const backdrop = document.getElementById("landingSidebarBackdrop");
const sidebar = document.getElementById("landingSidebar");
const openSidebar = () => {
	document.body.classList.add("landing-sidebar-open");
	sidebar.setAttribute("aria-hidden", "false");
};
const closeSidebar = () => {
	document.body.classList.remove("landing-sidebar-open");
	sidebar.setAttribute("aria-hidden", "true");
};
if (openBtn) openBtn.addEventListener("click", openSidebar);
if (closeBtn) closeBtn.addEventListener("click", closeSidebar);

// ── Landing Pages Flash Auto-Dismiss (.azad-flash-item) ──
// Logout / success flashes previously stayed forever on landing pages
// because landing.html loads landing.js only (no base-helpers.js).
document.querySelectorAll(".azad-flash-item").forEach((el) => {
	if (el.dataset.azadFlashDismiss) return;
	// Danger is the donor/user-facing error: it stays until the page is left so
	// it cannot disappear while someone is still reading why their action failed.
	if (el.classList.contains("azad-flash-item--danger")) return;
	el.dataset.azadFlashDismiss = "1";

	const isWarning = el.classList.contains("azad-flash-item--warning");
	const duration = isWarning ? 7000 : 3500;

	el.style.position = "relative";
	el.style.overflow = "hidden";
	const bar = document.createElement("span");
	bar.style.cssText =
		"position:absolute; inset:auto 0 0 0; height:3px; background:currentColor; opacity:0.35; transform-origin:left center; transform:scaleX(1); transition:transform " +
		Math.max(150, duration - 300) +
		"ms linear;";
	requestAnimationFrame(() => (bar.style.transform = "scaleX(0.01)"));
	el.appendChild(bar);

	setTimeout(() => {
		el.style.transition = "opacity 0.35s ease, transform 0.35s ease";
		el.style.opacity = "0";
		el.style.transform = "translateY(-6px)";
		setTimeout(() => el.remove(), 400);
	}, duration);
});
if (backdrop) backdrop.addEventListener("click", closeSidebar);
document.querySelectorAll(".landing-scroll-link").forEach((a) => {
	a.addEventListener("click", () => closeSidebar());
});
