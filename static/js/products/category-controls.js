(($) => {
	const t = (key, ar) => {
		if (typeof window.t === "function") {
			const translated = window.t(key);
			if (translated && translated !== key) return translated;
		}
		const lang = (window.I18N_LANG || document.documentElement.lang || "ar").split("-")[0];
		return lang === "en" ? key : ar || key;
	};

	function announce(message, isError) {
		// Keep the long-standing visible error alert alongside the new polite
		// live region: a failed save must never be silent for assistive-tech or
		// sighted users alike.
		if (isError && typeof window.alert === "function") window.alert(message);
		let region = document.getElementById("categoryControlsStatus");
		if (!region) {
			region = document.createElement("div");
			region.id = "categoryControlsStatus";
			region.className = "sr-only";
			document.body.appendChild(region);
		}
		region.setAttribute("role", isError ? "alert" : "status");
		region.setAttribute("aria-live", isError ? "assertive" : "polite");
		region.textContent = message || "";
	}

	function optionLabel(cat) {
		return (cat.name_ar || cat.name || "").trim() || cat.name;
	}

	function updateOption($select, cat) {
		const label = optionLabel(cat);
		let $opt = $select.find(`option[value="${cat.id}"]`);
		if ($opt.length) {
			$opt
				.text(label)
				.attr("data-name", cat.name || "")
				.attr("data-name-ar", cat.name_ar || "")
				.attr("data-description", cat.description || "");
		} else {
			$opt = $("<option></option>")
				.val(String(cat.id))
				.text(label)
				.attr("data-name", cat.name || "")
				.attr("data-name-ar", cat.name_ar || "")
				.attr("data-description", cat.description || "");
			$select.append($opt);
		}
		$select.val(String(cat.id));
	}

	function toggleActions($wrap, categoryId) {
		const enabled = categoryId && String(categoryId) !== "0";
		$wrap.find(".js-category-edit, .js-category-delete").prop("disabled", !enabled);
	}

	function resetModal($modal) {
		$modal.removeData("edit-id");
		$modal.find(".js-category-modal-title").text(t("Add_Product_Category", "إضافة فئة منتجات"));
		$modal.find(".js-category-save-label").text(t("Save_Category", "حفظ الفئة"));
		$modal.find("#category_name, #category_name_ar, #category_description").val("");
	}

	function fillModalFromOption($modal, $opt) {
		$modal.find("#category_name").val($opt.attr("data-name") || $opt.text());
		$modal.find("#category_name_ar").val($opt.attr("data-name-ar") || "");
		$modal.find("#category_description").val($opt.attr("data-description") || "");
	}

	window.initProductCategoryControls = (opts) => {
		const $select = $(opts.select || "#product_category");
		const $wrap = $(opts.wrap || ".js-category-actions");
		const $modal = $(opts.modal || "#categoryModal");
		const csrf = opts.csrf || $('input[name="csrf_token"]').first().val();

		function selectedId() {
			return $select.val();
		}

		function selectedOption() {
			const id = selectedId();
			if (!id || id === "0") return $();
			return $select.find(`option[value="${id}"]`);
		}

		$select.on("change", () => {
			toggleActions($wrap, selectedId());
		});
		toggleActions($wrap, selectedId());

		$wrap.on("click", ".js-category-add", () => {
			resetModal($modal);
			$modal.modal("show");
		});

		$wrap.on("click", ".js-category-edit", () => {
			const $opt = selectedOption();
			if (!$opt.length) return;
			resetModal($modal);
			$modal.data("edit-id", selectedId());
			$modal.find(".js-category-modal-title").text(t("Edit_Category", "تعديل فئة المنتجات"));
			$modal.find(".js-category-save-label").text(t("Save Changes", "حفظ التعديلات"));
			fillModalFromOption($modal, $opt);
			$modal.modal("show");
		});

		$wrap.on("click", ".js-category-delete", () => {
			const id = selectedId();
			if (!id || id === "0") return;
			const label = selectedOption().text();
			if (
				!window.confirm(
					`${t("Delete_Category", "حذف الفئة")} «${label}»؟\n${t("Cannot delete a category that still has products", "لن يُسمح إذا كانت مرتبطة بمنتجات.")}`,
				)
			)
				return;

			$.ajax({
				url: opts.deleteUrl(id),
				method: "POST",
				headers: { "X-CSRFToken": csrf },
				success: (res) => {
					if (!res.success) {
						announce(res.error || t("Failed_To_Save", "فشل الحذف"), true);
						return;
					}
					announce(t("Delete_Category", "تم الحذف"));
					$select.find(`option[value="${id}"]`).remove();
					$select.val("0").trigger("change");
					$(".pc-empty-categories").toggle($select.find('option[value!="0"]').length === 0);
				},
				error: (xhr) => {
					announce(xhr.responseJSON?.error || t("Failed_To_Save", "خطأ في الحذف"), true);
				},
			});
		});

		$modal.on("click", ".js-category-save", function () {
			const name = $("#category_name").val().trim();
			if (!name) {
				announce(t("Required", "أدخل اسم الفئة"), true);
				return;
			}
			const editId = $modal.data("edit-id");
			const payload = {
				name: name,
				name_ar: $("#category_name_ar").val().trim() || null,
				description: $("#category_description").val().trim() || null,
			};
			const $btn = $(this).prop("disabled", true);
			$.ajax({
				url: editId ? opts.updateUrl(editId) : opts.createUrl,
				method: "POST",
				contentType: "application/json",
				headers: { "X-CSRFToken": csrf },
				data: JSON.stringify(payload),
				success: (res) => {
					$btn.prop("disabled", false);
					if (!res.success) {
						announce(res.error || t("Failed_To_Save", "فشل الحفظ"), true);
						return;
					}
					updateOption($select, res.category);
					$select.trigger("change");
					$(".pc-empty-categories").hide();
					$modal.modal("hide");
					resetModal($modal);
				},
				error: (xhr) => {
					$btn.prop("disabled", false);
					announce(xhr.responseJSON?.error || t("Failed_To_Save", "خطأ في الحفظ"), true);
				},
			});
		});

		$modal.on("hidden.bs.modal", () => {
			resetModal($modal);
		});
	};

	window.initCategoryListControls = (opts) => {
		const $modal = $(opts.modal || "#categoryModal");
		const csrf = opts.csrf || $('input[name="csrf_token"]').first().val();

		$(document).on("click", ".js-category-row-edit", function () {
			const $btn = $(this);
			resetModal($modal);
			$modal.data("edit-id", $btn.data("id"));
			$modal.find(".js-category-modal-title").text(t("Edit_Category", "تعديل فئة المنتجات"));
			$modal.find(".js-category-save-label").text(t("Save Changes", "حفظ التعديلات"));
			$modal.find("#category_name").val($btn.data("name") || "");
			$modal.find("#category_name_ar").val($btn.data("name-ar") || "");
			$modal.find("#category_description").val($btn.data("description") || "");
			$modal.modal("show");
		});

		$(document).on("click", ".js-category-row-delete", function () {
			const $btn = $(this);
			const id = $btn.data("id");
			const label = $btn.data("label") || "";
			if (!window.confirm(`${t("Delete_Category", "حذف الفئة")} «${label}»؟`)) return;
			$.ajax({
				url: opts.deleteUrl(id),
				method: "POST",
				headers: { "X-CSRFToken": csrf },
				success: (res) => {
					if (!res.success) {
						announce(res.error || t("Failed_To_Save", "فشل الحذف"), true);
						return;
					}
					$btn.closest("tr").fadeOut(200, function () {
						$(this).remove();
					});
				},
				error: (xhr) => {
					announce(xhr.responseJSON?.error || t("Failed_To_Save", "خطأ في الحذف"), true);
				},
			});
		});

		$modal.on("click", ".js-category-save", function () {
			const name = $("#category_name").val().trim();
			if (!name) {
				announce(t("Required", "أدخل اسم الفئة"), true);
				return;
			}
			const editId = $modal.data("edit-id");
			const payload = {
				name: name,
				name_ar: $("#category_name_ar").val().trim() || null,
				description: $("#category_description").val().trim() || null,
			};
			const $btn = $(this).prop("disabled", true);
			$.ajax({
				url: editId ? opts.updateUrl(editId) : opts.createUrl,
				method: "POST",
				contentType: "application/json",
				headers: { "X-CSRFToken": csrf },
				data: JSON.stringify(payload),
				success: () => {
					$btn.prop("disabled", false);
					window.location.reload();
				},
				error: (xhr) => {
					$btn.prop("disabled", false);
					announce(xhr.responseJSON?.error || t("Failed_To_Save", "خطأ في الحفظ"), true);
				},
			});
		});
	};
})(jQuery);
