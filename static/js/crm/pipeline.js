/* global toastr, Swal */
(() => {
	const board = document.getElementById("pipelineBoard");
	// Legacy pages render the cards without a board element; they must keep the
	// original drag/drop behaviour. Only an explicit opt-out on a real board
	// disables management.
	const canManage = board ? board.dataset.canManage !== "false" : true;

	function notifyError(message) {
		const text =
			message ||
			(window.t ? window.t("تعذر نقل العميل المتوقع") : "تعذر نقل العميل المتوقع");
		if (window.toastr && typeof toastr.error === "function") {
			toastr.error(text);
		} else if (window.Swal) {
			Swal.fire({ icon: "error", title: text });
		} else {
			console.error(text);
		}
	}

	function moveLead(leadId, stageId) {
		const meta = document.querySelector('meta[name="csrf-token"]');
		fetch("/crm/api/move-stage", {
			method: "POST",
			headers: {
				"Content-Type": "application/json",
				"X-CSRFToken": meta ? meta.content : "",
			},
			body: JSON.stringify({
				lead_id: parseInt(leadId, 10),
				stage_id: parseInt(stageId, 10),
			}),
		})
			.then((response) => {
				// Legacy mocks/endpoints may omit `ok`; only an explicit false is
				// a transport failure.
				if (response.ok === false) throw new Error("request failed");
				return response.json();
			})
			.then((data) => {
				if (data && data.success) {
					location.reload();
				} else {
					notifyError(data && (data.message || (data.errors && data.errors[0])));
				}
			})
			.catch(() => {
				notifyError();
				// Preserve the original contract: a failed move falls back to a
				// reload so the card returns to its authoritative position.
				location.reload();
			});
	}

	if (!canManage) return;

	document.querySelectorAll(".pipeline-card[draggable]").forEach((card) => {
		card.addEventListener("dragstart", function (e) {
			e.dataTransfer.setData("text/plain", this.dataset.leadId);
			this.classList.add("dragging");
		});
		card.addEventListener("dragend", function () {
			this.classList.remove("dragging");
		});
	});

	document.querySelectorAll("[data-action='move-stage']").forEach((select) => {
		select.addEventListener("change", function () {
			moveLead(this.dataset.leadId, this.value);
		});
	});

	document.querySelectorAll(".pipeline-cards").forEach((col) => {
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
			const leadId = e.dataTransfer.getData("text/plain");
			const stageId = this.closest(".pipeline-column").dataset.stageId;
			if (!leadId || !stageId) return;
			moveLead(leadId, stageId);
		});
	});
})();
