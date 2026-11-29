"""Real coverage tests for services/product_image_service.py.

Targets the missing tenant guard, the rejected-upload path, both ways of
resolving the tenant for reads/reordering, ignoring foreign images, and the
tenant-mismatch delete guard.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.product_image_service import ProductImageService


def _query(*, all_rows=None):
    q = MagicMock()
    q.filter_by.return_value = q
    q.order_by.return_value = q
    q.all.return_value = list(all_rows or [])
    return q


class TestUploadImage:
    def test_upload_without_tenant_raises(self):
        product = SimpleNamespace(id=1, tenant_id=None)
        with pytest.raises(ValueError, match="tenant_id required"):
            ProductImageService.upload_image(product, MagicMock(), "main")

    def test_rejected_upload_returns_none(self, mocker):
        mocker.patch("services.product_image_service.save_uploaded_file", return_value=None)
        add = mocker.patch("services.product_image_service.db.session.add")

        out = ProductImageService.upload_image(SimpleNamespace(id=1, tenant_id=5), MagicMock(), "main")

        assert out is None
        add.assert_not_called()

    def test_saved_upload_creates_image_row(self, mocker):
        mocker.patch(
            "services.product_image_service.save_uploaded_file",
            return_value="uploads/5/products/pic.webp",
        )
        add = mocker.patch("services.product_image_service.db.session.add")

        out = ProductImageService.upload_image(
            SimpleNamespace(id=1, tenant_id=5),
            MagicMock(),
            "gallery",
            caption_ar="صورة",
            caption_en="photo",
        )

        assert out.tenant_id == 5
        assert out.product_id == 1
        assert out.image_url == "/static/uploads/5/products/pic.webp"
        assert out.image_type == "gallery"
        assert out.caption_ar == "صورة"
        assert out.caption_en == "photo"
        add.assert_called_once_with(out)


class TestGetImages:
    def test_explicit_tenant_skips_product_lookup(self, mocker):
        product_model = mocker.patch("models.product.Product")
        image_model = mocker.patch("models.product_image.ProductImage")
        image_model.query.filter_by.return_value = _query()

        out = ProductImageService.get_images_for_product(1, image_type="main", tenant_id=5)

        assert out == []
        product_model.query.get.assert_not_called()
        image_model.query.filter_by.assert_called_once_with(product_id=1, tenant_id=5, is_active=True)

    def test_tenant_resolved_from_product(self, mocker):
        product_model = mocker.patch("models.product.Product")
        product_model.query.get.return_value = SimpleNamespace(tenant_id=5)
        image_model = mocker.patch("models.product_image.ProductImage")
        image_model.query.filter_by.return_value = _query()

        out = ProductImageService.get_images_for_product(1)

        assert out == []
        product_model.query.get.assert_called_once_with(1)
        image_model.query.filter_by.assert_called_once_with(product_id=1, tenant_id=5, is_active=True)

    def test_unknown_product_returns_empty(self, mocker):
        product_model = mocker.patch("models.product.Product")
        product_model.query.get.return_value = None
        image_model = mocker.patch("models.product_image.ProductImage")

        assert ProductImageService.get_images_for_product(1) == []
        image_model.query.filter_by.assert_not_called()


class TestReorderImages:
    def test_explicit_tenant_assigns_sort_order(self, mocker):
        image_model = mocker.patch("models.product_image.ProductImage")
        image = SimpleNamespace(product_id=1, tenant_id=5, sort_order=None)
        image_model.query.get.return_value = image

        ProductImageService.reorder_images(1, [9], tenant_id=5)

        assert image.sort_order == 0

    def test_foreign_image_is_ignored(self, mocker):
        image_model = mocker.patch("models.product_image.ProductImage")
        image = SimpleNamespace(product_id=2, tenant_id=5, sort_order=None)
        image_model.query.get.return_value = image

        ProductImageService.reorder_images(1, [9], tenant_id=5)

        assert image.sort_order is None

    def test_missing_image_is_ignored(self, mocker):
        image_model = mocker.patch("models.product_image.ProductImage")
        image_model.query.get.return_value = None

        ProductImageService.reorder_images(1, [9], tenant_id=5)


class TestDeleteImage:
    def test_missing_image_returns_none(self, mocker):
        image_model = mocker.patch("models.product_image.ProductImage")
        image_model.query.get.return_value = None
        assert ProductImageService.delete_image(1) is None

    def test_tenant_mismatch_returns_none(self, mocker):
        image_model = mocker.patch("models.product_image.ProductImage")
        image = SimpleNamespace(tenant_id=9, is_active=True)
        image_model.query.get.return_value = image

        assert ProductImageService.delete_image(1, tenant_id=5) is None
        assert image.is_active is True

    def test_matching_tenant_soft_deletes(self, mocker):
        image_model = mocker.patch("models.product_image.ProductImage")
        image = SimpleNamespace(tenant_id=5, is_active=True)
        image_model.query.get.return_value = image

        assert ProductImageService.delete_image(1, tenant_id=5) is image
        assert image.is_active is False

    def test_unscoped_delete_soft_deletes(self, mocker):
        image_model = mocker.patch("models.product_image.ProductImage")
        image = SimpleNamespace(tenant_id=5, is_active=True)
        image_model.query.get.return_value = image

        assert ProductImageService.delete_image(1) is image
        assert image.is_active is False
