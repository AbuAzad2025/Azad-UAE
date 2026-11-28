(() => {
	const board = document.getElementById("kanbanBoard");
	const feedback = document.getElementById("kanbanFeedback");
	// The classic shell carries the token in <meta name="csrf-token">; the
	// shared storefront-like shell may only expose it on the board element.
	// Read the meta first and fall back to the board attribute / form input so
	// drops cannot fail before the request is even sent.
	const csrfToken =
		document.querySelector('meta[name="csrf-token"]')?.content ||
		board?.dataset.csrfToken ||
		document.querySelector('input[name="csrf_token"]')?.value ||
		"";

	const announce = (message, isError) => {
		if (!feedback || !message) return;
		feedback.textContent = message;
		feedback.classList.remove("d-none", "alert-success", "alert-danger");
		feedback.classList.add(isError ? "alert-danger" : "alert-success");
		feedback.setAttribute("role", isError ? "alert" : "status");
	};

	// Feedback survives the reload that follows a successful move.
	const saved = sessionStorage.getItem("kanbanFeedback");
	if (saved) {
		announce(saved, sessionStorage.getItem("kanbanFeedbackError") === "1");
		sessionStorage.removeItem("kanbanFeedback");
		sessionStorage.removeItem("kanbanFeedbackError");
	}

	document.addEventListener("click", (event) => {
		const trigger = event.target.closest('[data-action="show-modal"]');
		if (!trigger || !trigger.dataset.target || !window.jQuery) return;
		window.jQuery(trigger.dataset.target).modal("show");
	});

	document.querySelectorAll(".kanban-card[draggable]").forEach((card) => {
		card.addEventListener("dragstart", function (e) {
			e.dataTransfer.setData("text/plain", this.dataset.taskId);
			this.classList.add("dragging");
		});
		card.addEventListener("dragend", function () {
			this.classList.remove("dragging");
		});
	});
	document.querySelectorAll(".kanban-cards").forEach((col) => {
		col.addEventListener("dragover", function (e) {
			e.preventDefault();
			this.classList.add("drag-over");
		});
		col.addEventListener("dragleave", function () {
			this.classList.remove("drag-over");
		});
		col.addEventListener("drop", function (e) {
			e.preventDefault();
			this.classList.remove("drag-over");
			const taskId = e.dataTransfer.getData("text/plain");
			const stageId = this.closest(".kanban-column").dataset.stageId;
			if (!taskId || !stageId) return;
			fetch("/projects/api/move-task", {
				method: "POST",
				headers: {
					"Content-Type": "application/json",
					"X-CSRFToken": csrfToken,
				},
				body: JSON.stringify({
					task_id: parseInt(taskId, 10),
					stage_id: parseInt(stageId, 10),
				}),
			})
				.then(async (response) => {
					let data = {};
					try {
						data = await response.json();
					} catch (_) {
						data = {};
					}
					// Older endpoints answered with a bare {success:true} body and no
					// Response.ok flag; treat an absent flag as success.
					if (data.success && response.ok !== false) {
						sessionStorage.setItem("kanbanFeedback", board?.dataset.moveSuccess || "");
						sessionStorage.setItem("kanbanFeedbackError", "0");
						location.reload();
					} else {
						announce(data.message || board?.dataset.moveError || "", true);
					}
				})
				.catch(() => {
					announce(board?.dataset.moveError || "", true);
					// Preserve the original fallback: a network failure reloads the
					// board so the card snaps back to its server-side stage.
					location.reload();
				});
		});
	});
})();
