"""Cov4: product_image_service — upload/get/reorder/delete arcs.

The upload path now delegates to ``save_uploaded_file``, which enforces the
extension allowlist, the 5 MB cap, a content signature and secure_filename.
These tests pin that the service passes a real upload through that gate with
its declared image allowlist, instead of writing a client-named file itself.
"""

from __future__ import annotations

from io import BytesIO
from unittest.mock import patch

from werkzeug.datastructures import FileStorage

from services.product_image_service import IMAGE_EXTENSIONS, ProductImageService

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 48


def _png_upload(filename="Photo.png"):
    """A real FileStorage with valid PNG bytes (no client-controlled path)."""
    return FileStorage(stream=BytesIO(PNG_BYTES), filename=filename)


def _safe_path(product, filename="Photo.png"):
    """The relative path a hardened save_uploaded_file would return."""
    return f"uploads/tenants/{product.tenant_id}/products/{filename}"


def _patch_safe_save(product):
    return patch(
        "services.product_image_service.save_uploaded_file",
        return_value=_safe_path(product),
    )


def test_upload_image(app, db_session, sample_product):
    f = _png_upload()
    with (
        app.app_context(),
        _patch_safe_save(sample_product) as save,
    ):
        img = ProductImageService.upload_image(sample_product, f, "main", caption_ar="ع", caption_en="en")
        assert img.image_url == f"/static/{_safe_path(sample_product)}"
        save.assert_called_once()
        saved_file, rel_dir, allowlist = save.call_args.args
        assert saved_file is f
        assert rel_dir == f"uploads/tenants/{sample_product.tenant_id}/products"
        assert allowlist is IMAGE_EXTENSIONS
        assert set(allowlist) == {"png", "jpg", "jpeg", "gif", "webp"}
    db_session.flush()


def test_get_images_filter(app, db_session, sample_product):
    with app.app_context(), _patch_safe_save(sample_product) as save:
        f = _png_upload()
        img = ProductImageService.upload_image(sample_product, f, "main", caption_ar="ع", caption_en="en")
        db_session.flush()
        assert img.image_url == f"/static/{_safe_path(sample_product)}"
        save.assert_called_once()
        assert save.call_args.args[2] is IMAGE_EXTENSIONS
        assert ProductImageService.get_images_for_product(sample_product.id) != []
        assert ProductImageService.get_images_for_product(sample_product.id, image_type="main") != []
        assert ProductImageService.get_images_for_product(sample_product.id, image_type="nope") == []
        assert ProductImageService.get_images_for_product(999999999) == []


def test_reorder_only_matching_product(app, db_session, sample_product):
    with app.app_context(), _patch_safe_save(sample_product):
        f = _png_upload()
        ProductImageService.upload_image(sample_product, f, "main", caption_ar="Test", caption_en="Test")
        db_session.flush()
        imgs = ProductImageService.get_images_for_product(sample_product.id)
        img = imgs[0]
        before = img.sort_order
        ProductImageService.reorder_images(sample_product.id + 999999, [img.id])
        db_session.refresh(img)
        assert img.sort_order == before  # wrong-product branch leaves order unchanged
        ProductImageService.reorder_images(sample_product.id, [img.id])
        assert img.sort_order == 0
        ProductImageService.reorder_images(sample_product.id, [999999999])  # missing -> skip


def test_delete_image(app, db_session, sample_product):
    from models.product_image import ProductImage

    with app.app_context(), _patch_safe_save(sample_product):
        f = _png_upload()
        ProductImageService.upload_image(sample_product, f, "main", caption_ar="Test", caption_en="Test")
        db_session.flush()
        imgs = ProductImage.query.filter_by(product_id=sample_product.id).all()
        ProductImageService.delete_image(imgs[0].id)
        assert imgs[0].is_active is False
        assert ProductImageService.delete_image(999999999) is None
