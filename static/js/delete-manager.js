/**
 * Delete Manager - نظام حذف موحد واحترافي
 * إدارة عمليات الحذف في كل النظام مع تأكيد وتجربة موحدة
 */

/* global Swal, toastr */

(($) => {
	const ENDPOINTS = {
		customers: {
			method: "POST",
			delete: (id) => `/customers/${id}/delete`,
			restore: null,
		},
		suppliers: {
			method: "POST",
			delete: (id) => `/suppliers/${id}/delete`,
			restore: null,
		},
		products: {
			method: "POST",
			delete: (id) => `/products/${id}/delete`,
			restore: null,
		},
		sales: {
			method: "POST",
			delete: (id) => `/sales/${id}/delete`,
			restore: (id) => `/sales/${id}/restore`,
		},
		purchases: {
			method: "POST",
			delete: (id) => `/purchases/${id}/delete`,
			restore: null,
		},
		receipts: {
			method: "POST",
			delete: (id) => `/payments/receipts/${id}/delete`,
			restore: (id) => `/payments/receipts/${id}/restore`,
		},
		payments: {
			method: "POST",
			delete: (id) => `/payments/payments/${id}/delete`,
			restore: (id) => `/payments/payments/${id}/restore`,
		},
		expenses: {
			method: "POST",
			delete: (id) => `/expenses/${id}/delete`,
			restore: (id) => `/expenses/${id}/restore`,
		},
		cheques: {
			method: "POST",
			delete: (id) => `/cheques/${id}/delete`,
			restore: (id) => `/cheques/${id}/restore`,
		},
		users: {
			method: "POST",
			delete: (id) => `/users/${id}/delete`,
			restore: null,
		},
		warehouses: {
			method: "POST",
			delete: (id) => `/warehouse/${id}/delete`,
			restore: null,
		},
		leads: {
			method: "POST",
			delete: (id) => `/crm/leads/${id}/delete`,
			restore: (id) => `/crm/leads/${id}/restore`,
		},
	};

	function normalizeType(itemType) {
		const raw = String(itemType || "")
			.trim()
			.toLowerCase();
		if (!raw) return "";
		if (ENDPOINTS[raw]) return raw;
		const singularToPlural = {
			customer: "customers",
			supplier: "suppliers",
			product: "products",
			sale: "sales",
			purchase: "purchases",
			receipt: "receipts",
			payment: "payments",
			expense: "expenses",
			cheque: "cheques",
			user: "users",
			warehouse: "warehouses",
			lead: "leads",
		};
		return singularToPlural[raw] || raw;
	}

	function csrfToken() {
		return (
			$('input[name="csrf_token"]').val() || $('meta[name="csrf-token"]').attr("content") || ""
		);
	}

	// SweetAlert2 is lazy-loaded on the click that opens the dialog. Wait for
	// it so a fresh page load does not throw `Swal is not defined`.
	function ensureSwal() {
		if (window.Swal || globalThis.Swal) return Promise.resolve();
		if (window.lazyLoad && typeof window.lazyLoad.sweetalert2 === "function") {
			// The click listener in partials/scripts.html may already have
			// claimed the load, so poll for the global instead of trusting a
			// second call to loadScript() to wait for the same tag.
			window.lazyLoad.sweetalert2();
		}
		return new Promise((resolve) => {
			let attempts = 0;
			const check = () => {
				if (window.Swal || globalThis.Swal || attempts++ >= 100) {
					resolve();
					return;
				}
				setTimeout(check, 20);
			};
			check();
		});
	}

	function isSupportedAction(itemType, action) {
		const normalized = normalizeType(itemType);
		return Boolean(ENDPOINTS[normalized] && typeof ENDPOINTS[normalized][action] === "function");
	}

	function resolveActionUrl(itemType, itemId, action) {
		const normalized = normalizeType(itemType);
		if (!isSupportedAction(normalized, action)) return null;
		return ENDPOINTS[normalized][action](itemId);
	}

	function getSafeRedirectUrl(url) {
		if (window.AzadUtils && typeof window.AzadUtils.safeRedirectUrl === "function") {
			return window.AzadUtils.safeRedirectUrl(url);
		}
		if (url == null) return null;
		const raw = String(url).trim();
		if (raw.startsWith("/") && !raw.startsWith("//")) return raw;
		try {
			const parsed = new URL(raw, window.location.origin);
			if (parsed.origin === window.location.origin) {
				return parsed.pathname + parsed.search + parsed.hash;
			}
		} catch (_e) {
			return null;
		}
		return null;
	}

	// =====================================
	// حذف عنصر عام
	// =====================================
	function deleteItemInternal(itemType, itemId, itemName, redirectUrl) {
		const escapeHtml = (value) =>
			typeof window.AzadUtils?.escapeHtml === "function"
				? window.AzadUtils.escapeHtml(value)
				: String(value == null ? "" : value)
						.replace(/&/g, "&amp;")
						.replace(/</g, "&lt;")
						.replace(/>/g, "&gt;")
						.replace(/"/g, "&quot;")
						.replace(/'/g, "&#39;");
		const safeItemName = escapeHtml(itemName);
		const normalizedType = normalizeType(itemType);
		const safeRedirect = getSafeRedirectUrl(redirectUrl);
		const deleteUrl = resolveActionUrl(normalizedType, itemId, "delete");
		if (!deleteUrl) {
			Swal.fire({
				icon: "info",
				title: "عملية غير مدعومة",
				text: "هذا النوع لا يدعم الحذف من هذه الشاشة حالياً.",
			});
			return;
		}

		const messages = {
			customers: {
				title: "حذف عميل",
				text: "تنبيه: سيتم إيقاف العميل إذا كان له سجلات مالية، أو حذفه نهائياً إذا كان جديداً.",
			},
			suppliers: {
				title: "حذف مورد",
				text: "تنبيه: سيتم إيقاف المورد إذا كان له سجلات مالية، أو حذفه نهائياً إذا كان جديداً.",
			},
			products: {
				title: "حذف منتج",
				text: "تنبيه: سيتم إيقاف المنتج إذا كان مرتبطاً بعمليات بيع/شراء، أو حذفه نهائياً إذا كان غير مرتبط.",
			},
			sales: {
				title: "حذف فاتورة مبيعات",
				text: "تنبيه: سيتم إلغاء الفاتورة إذا كان لها ارتباطات مالية (دفعات/شيكات)، أو حذفها نهائياً إذا كانت غير مرتبطة.",
			},
			purchases: {
				title: "حذف فاتورة شراء",
				text: "تنبيه: سيتم إلغاء الفاتورة إذا كان لها ارتباطات مالية، أو حذفها نهائياً إذا كانت غير مرتبطة.",
			},
			receipts: {
				title: "حذف سند قبض",
				text: "تنبيه: سيتم إلغاء السند إذا كان مرتبطاً بشيكات، أو حذفه نهائياً إذا كان غير مرتبط.",
			},
			payments: {
				title: "حذف سند صرف",
				text: "تنبيه: سيتم إلغاء السند إذا كان مرتبطاً بعمليات أخرى، أو حذفه نهائياً إذا كان غير مرتبط.",
			},
			expenses: {
				title: "حذف مصروف",
				text: "تنبيه: سيتم إلغاء المصروف وعكس القيد المحاسبي المرتبط به.",
			},
			cheques: {
				title: "حذف شيك",
				text: "تنبيه: سيتم إلغاء الشيك إذا كان مرتبطاً بسندات، أو حذفه نهائياً إذا كان غير مرتبط.",
			},
			users: {
				title: "حذف مستخدم",
				text: "سيتم إلغاء تفعيل المستخدم وليس حذفه نهائياً.",
			},
			warehouses: {
				title: "حذف مستودع",
				text: "تنبيه: سيتم إيقاف المستودع إذا كان يحتوي على حركات مخزنية، أو حذفه نهائياً إذا كان فارغاً.",
			},
			leads: {
				title: "حذف عميل متوقع",
				text: "سيتم إخفاء العميل المتوقع من القائمة، وتبقى سجلاته محفوظة.",
			},
		};

		const msg = messages[normalizedType] || {
			title: "حذف",
			text: "هل أنت متأكد من الحذف؟",
		};

		Swal.fire({
			title: msg.title,
			html: `
        <p><strong>${safeItemName}</strong></p>
        <p class="text-muted">${msg.text}</p>
      `,
			icon: "warning",
			showCancelButton: true,
			confirmButtonColor: "#d33",
			cancelButtonColor: "#6c757d",
			confirmButtonText: '<i class="fas fa-trash mr-2"></i>نعم، احذف',
			cancelButtonText: '<i class="fas fa-times mr-2"></i>إلغاء',
			reverseButtons: true,
			showLoaderOnConfirm: true,
			preConfirm: () => {
				const form = document.createElement("form");
				form.method = "POST";
				form.action = deleteUrl;

				const csrfInput = document.createElement("input");
				csrfInput.type = "hidden";
				csrfInput.name = "csrf_token";
				csrfInput.value = csrfToken();
				form.appendChild(csrfInput);

				// The POST navigates away, so carry the caller's redirect to the
				// next page load instead of ignoring the 4th argument.
				if (safeRedirect) {
					try {
						sessionStorage.setItem("azadDeleteRedirect", safeRedirect);
					} catch (_e) {
						/* storage disabled — stay on the default redirect */
					}
				}

				document.body.appendChild(form);
				form.submit();

				return new Promise(() => {});
			},
			allowOutsideClick: () => !Swal.isLoading(),
		});
	}

	window.deleteItem = (itemType, itemId, itemName, redirectUrl) => {
		// When SweetAlert2 is already loaded (the common case), open the dialog
		// synchronously so the caller's click gesture is preserved. Only defer
		// when the library genuinely has to be loaded first.
		if (window.Swal || globalThis.Swal) {
			deleteItemInternal(itemType, itemId, itemName, redirectUrl);
			return;
		}
		ensureSwal().then(() => deleteItemInternal(itemType, itemId, itemName, redirectUrl));
	};

	// =====================================
	// حذف عدة عناصر
	// =====================================
	window.deleteMultiple = (itemIds, itemType, redirectUrl) => {
		if (!itemIds || itemIds.length === 0) {
			if (window.toastr) {
				toastr.warning("يرجى تحديد عنصر واحد على الأقل.");
			} else {
				window.alert("يرجى تحديد عنصر واحد على الأقل.");
			}
			return;
		}

		Swal.fire({
			title: "حذف متعدد",
			html: `
        <p>سيتم حذف <strong>${itemIds.length}</strong> عنصر/عناصر</p>
        <p class="text-muted">سيتم تنفيذ حذف آمن لكل عنصر حسب نوعه.</p>
      `,
			icon: "warning",
			showCancelButton: true,
			confirmButtonColor: "#d33",
			cancelButtonColor: "#6c757d",
			confirmButtonText: '<i class="fas fa-trash mr-2"></i>نعم، احذف الكل',
			cancelButtonText: '<i class="fas fa-times mr-2"></i>إلغاء',
			reverseButtons: true,
			showLoaderOnConfirm: true,
			preConfirm: async () => {
				const normalizedType = normalizeType(itemType);
				if (!isSupportedAction(normalizedType, "delete")) {
					Swal.showValidationMessage("هذا النوع لا يدعم الحذف المتعدد من هذه الشاشة.");
					return false;
				}

				const token = csrfToken();
				for (const id of itemIds) {
					const url = resolveActionUrl(normalizedType, id, "delete");
					const response = await fetch(url, {
						method: "POST",
						headers: {
							"X-CSRFToken": token,
						},
						credentials: "same-origin",
					});
					if (!response.ok) {
						Swal.showValidationMessage(`فشل حذف العنصر رقم ${id}`);
						return false;
					}
				}
				return true;
			},
			allowOutsideClick: () => !Swal.isLoading(),
		}).then((result) => {
			if (result.isConfirmed) {
				Swal.fire({
					icon: "success",
					title: "تم الحذف بنجاح",
					text: `تم حذف ${itemIds.length} عنصر/عناصر بنجاح`,
					timer: 2000,
					showConfirmButton: false,
				}).then(() => {
					const safeRedirect = getSafeRedirectUrl(redirectUrl);
					if (safeRedirect) {
						window.location.href = safeRedirect;
					} else {
						location.reload();
					}
				});
			}
		});
	};

	// =====================================
	// حذف صف (في الجداول)
	// =====================================
	window.deleteTableRow = (rowElement, confirmMessage = "هل أنت متأكد من الحذف؟") => {
		Swal.fire({
			title: "تأكيد الحذف",
			text: confirmMessage,
			icon: "warning",
			showCancelButton: true,
			confirmButtonColor: "#d33",
			cancelButtonColor: "#6c757d",
			confirmButtonText: '<i class="fas fa-trash mr-2"></i>نعم',
			cancelButtonText: '<i class="fas fa-times mr-2"></i>إلغاء',
			reverseButtons: true,
		}).then((result) => {
			if (result.isConfirmed) {
				$(rowElement).fadeOut(300, function () {
					$(this).remove();
					if (window.toastr) {
						toastr.success("تم الحذف");
					}
				});
			}
		});
	};

	// =====================================
	// استعادة عنصر محذوف
	// =====================================
	window.restoreItem = (itemId, itemType, itemName) => {
		const normalizedType = normalizeType(itemType);
		const restoreUrl = resolveActionUrl(normalizedType, itemId, "restore");
		if (!restoreUrl) {
			Swal.fire({
				icon: "info",
				title: "الاستعادة غير متاحة",
				text: "هذا النوع لا يدعم مسار الاستعادة في النظام الحالي.",
			});
			return;
		}

		Swal.fire({
			title: "استعادة العنصر",
			html: `<p>هل تريد استعادة: <strong>${itemName}</strong>؟</p>`,
			icon: "question",
			showCancelButton: true,
			confirmButtonColor: "#28a745",
			cancelButtonColor: "#6c757d",
			confirmButtonText: '<i class="fas fa-undo mr-2"></i>نعم، استعد',
			cancelButtonText: '<i class="fas fa-times mr-2"></i>إلغاء',
			reverseButtons: true,
			showLoaderOnConfirm: true,
			preConfirm: () =>
				$.ajax({
					url: restoreUrl,
					method: "POST",
					headers: {
						"X-CSRFToken": csrfToken(),
					},
				})
					.then((response) => response)
					.catch((error) => {
						Swal.showValidationMessage(
							`حدث خطأ: ${error.responseJSON?.message || "خطأ غير معروف"}`,
						);
					}),
			allowOutsideClick: () => !Swal.isLoading(),
		}).then((result) => {
			if (result.isConfirmed) {
				Swal.fire({
					icon: "success",
					title: "تمت الاستعادة",
					text: "تمت استعادة العنصر بنجاح",
					timer: 2000,
					showConfirmButton: false,
				}).then(() => {
					location.reload();
				});
			}
		});
	};

	// =====================================
	// تهيئة أزرار الحذف التلقائية
	// =====================================
	$(document).on("click", "[data-delete-item]", function (e) {
		e.preventDefault();
		const $btn = $(this);
		const itemId = $btn.data("delete-item");
		const itemType = $btn.data("item-type");
		const itemName = $btn.data("item-name") || "هذا العنصر";
		const _redirectUrl = $btn.data("redirect-url");

		deleteItem(itemType, itemId, itemName, _redirectUrl);
	});

	$(document).on("click", "[data-delete-row]", function (e) {
		e.preventDefault();
		const $btn = $(this);
		const rowElement = $btn.closest("tr, .product-line, [data-row]");
		const confirmMessage = $btn.data("confirm-message") || "هل أنت متأكد من حذف هذا السطر؟";

		deleteTableRow(rowElement, confirmMessage);
	});

	$(document).on("click", "[data-restore-item]", function (e) {
		e.preventDefault();
		const $btn = $(this);
		const itemId = $btn.data("restore-item");
		const itemType = $btn.data("item-type");
		const itemName = $btn.data("item-name") || "هذا العنصر";

		restoreItem(itemId, itemType, itemName);
	});

	// Consume a redirect requested by deleteItem() before the form POST.
	(function applyDeleteRedirect() {
		try {
			const target = sessionStorage.getItem("azadDeleteRedirect");
			if (target) {
				sessionStorage.removeItem("azadDeleteRedirect");
				window.location.replace(target);
			}
		} catch (_e) {
			/* storage disabled */
		}
	})();
})(jQuery);
