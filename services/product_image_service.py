from extensions import db
from utils.helpers import save_uploaded_file
from utils.static_asset_paths import tenant_upload_dir

# Same allowlist the product routes use. save_uploaded_file applies it together
# with secure_filename, the 5MB size cap and a content-signature check, so a
# client cannot choose the destination path or smuggle a script as an image.
IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}


class ProductImageService:
    @staticmethod
    def upload_image(product, file, image_type, caption_ar=None, caption_en=None):
        from models.product_image import ProductImage

        tenant_id = getattr(product, "tenant_id", None)
        if not tenant_id:
            raise ValueError("tenant_id required")
        rel_dir = tenant_upload_dir(tenant_id, "products")
        saved_path = save_uploaded_file(file, rel_dir, IMAGE_EXTENSIONS)
        if not saved_path:
            return None
        image = ProductImage(
            tenant_id=tenant_id,
            product_id=product.id,
            image_url=f"/static/{saved_path}",
            image_type=image_type,
            caption_ar=caption_ar,
            caption_en=caption_en,
        )
        db.session.add(image)
        return image

    @staticmethod
    def get_images_for_product(product_id, image_type=None, tenant_id=None):
        from models.product import Product
        from models.product_image import ProductImage

        if tenant_id is None:
            product = Product.query.get(product_id)
            tenant_id = getattr(product, "tenant_id", None) if product is not None else None
        if tenant_id is None:
            return []
        query = ProductImage.query.filter_by(product_id=product_id, tenant_id=tenant_id, is_active=True)
        if image_type:
            query = query.filter_by(image_type=image_type)
        return query.order_by(ProductImage.sort_order).all()

    @staticmethod
    def reorder_images(product_id, ordered_ids, tenant_id=None):
        from models.product import Product
        from models.product_image import ProductImage

        if tenant_id is None:
            product = Product.query.get(product_id)
            tenant_id = getattr(product, "tenant_id", None) if product is not None else None
        if tenant_id is None:
            return
        for idx, img_id in enumerate(ordered_ids):
            img = ProductImage.query.get(img_id)
            if img and img.product_id == product_id and img.tenant_id == tenant_id:
                img.sort_order = idx

    @staticmethod
    def delete_image(image_id, tenant_id=None):
        from models.product_image import ProductImage

        img = ProductImage.query.get(image_id)
        if not img:
            return None
        if tenant_id is not None and img.tenant_id != tenant_id:
            return None
        img.is_active = False
        return img
