"""Undo the most recent applied import batch."""
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.utils import timezone

from Product.models import (ProductColorImg, ProductImage, ProductImportBatch,
                            ProductImportBatchItem as Item, ProductInfo, ProductInstance,
                            ProductTag)

# Shared Postgres transaction advisory lock key so concurrent imports and
# rollbacks serialize cleanly without TOCTOU races.
IMPORT_ADVISORY_LOCK_KEY = 728391041


def acquire_import_lock():
    """Serialize competing import/rollback transactions on PostgreSQL."""
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [IMPORT_ADVISORY_LOCK_KEY])


class RollbackRefused(Exception):
    pass


def latest_applied():
    return ProductImportBatch.objects.filter(status=ProductImportBatch.STATUS_APPLIED).first()


def blockers(batch):
    """Reasons the batch cannot be rolled back (empty list = OK)."""
    from Order.models import CompleteSet, OrderLineItem

    out = []
    latest = latest_applied()
    if batch.status != ProductImportBatch.STATUS_APPLIED:
        out.append('这一批已经回滚过了')
        return out
    if latest is None or latest.pk != batch.pk:
        out.append(f'只能回滚最近一批（#{latest.pk if latest else "-"}）')
    created_inst = list(batch.items.filter(kind='productinstance', action=Item.ACTION_CREATE)
                        .values_list('object_id', flat=True))
    if created_inst:
        n = CompleteSet.objects.filter(frame_id__in=created_inst).count()
        n += OrderLineItem.objects.filter(product_id__in=created_inst).count()
        if n:
            out.append(f'本批新建的 SKU 已被 {n} 个订单/购物车条目引用，删除会连带删除订单，不能回滚')
    created_info = list(batch.items.filter(kind='productinfo', action=Item.ACTION_CREATE)
                        .values_list('object_id', flat=True))
    if created_info:
        from Product.models import ProductReview
        n = ProductReview.objects.filter(product_id__in=created_info).count()
        if n:
            out.append(f'本批新建的产品已有 {n} 条评论，不能回滚')
    return out


def rollback_batch(batch, user=None):
    files = []
    with transaction.atomic():
        acquire_import_lock()
        # Lock applied batches in deterministic PK order before checking eligibility
        list(
            ProductImportBatch.objects.select_for_update()
            .filter(status=ProductImportBatch.STATUS_APPLIED)
            .order_by('pk')
        )
        batch = ProductImportBatch.objects.select_for_update().get(pk=batch.pk)
        problems = blockers(batch)
        if problems:
            raise RollbackRefused('；'.join(problems))
        items = list(batch.items.all())
        created = {}
        for it in items:
            if it.action == Item.ACTION_CREATE:
                created.setdefault(it.kind, []).append(it.object_id)
                if it.file:
                    files.append(it.file)
        ProductImage.objects.filter(pk__in=created.get('productimage', [])).delete()
        ProductInstance.objects.filter(pk__in=created.get('productinstance', [])).delete()
        ProductInfo.objects.filter(pk__in=created.get('productinfo', [])).delete()

        for it in reversed(items):
            if it.action == Item.ACTION_UPDATE and it.kind == 'productinfo':
                obj = ProductInfo.objects.select_for_update().get(pk=it.object_id)
                before = dict(it.before or {})
                tags = before.pop('_tags', {})
                for f, v in before.items():
                    setattr(obj, f, v)
                obj.save()
                for cat, ids in tags.items():
                    current = obj.productTag.all()
                    for tag in current:
                        in_cat = (tag.category == cat or
                                  (cat == 'other' and tag.category not in ('Shape', 'Material')))
                        if in_cat and tag.pk not in ids:
                            tag.product.remove(obj)
                    for tag in ProductTag.objects.filter(pk__in=ids):
                        tag.product.add(obj)
            elif it.action == Item.ACTION_UPDATE and it.kind == 'productinstance':
                obj = ProductInstance.objects.select_for_update().get(pk=it.object_id)
                for f, v in (it.before or {}).items():
                    setattr(obj, f, v)
                obj.save()
        # retired SKUs and replaced images last: old SKU names are free now
        # that the new ones are gone, and new images are already deleted.
        for it in items:
            if it.action == Item.ACTION_RETIRE:
                if it.kind == 'productinstance':
                    ProductInstance.objects.filter(pk=it.object_id).update(**it.before)
                elif it.kind == 'productimage':
                    before = dict(it.before or {})
                    inst_id = before.pop('productInstance_id', None)
                    image_name = before.pop('image', '')
                    if inst_id and ProductInstance.objects.filter(pk=inst_id).exists():
                        if ProductImage.objects.filter(pk=it.object_id).exists():
                            raise RollbackRefused(f'图片记录 #{it.object_id} 已存在冲突，无法回滚')
                        restored = ProductImage(
                            id=it.object_id,
                            productInstance_id=inst_id,
                            alt=before.get('alt', ''),
                            image_type=before.get('image_type', 'carousel'),
                            sort_order=before.get('sort_order', 0),
                            white_background=bool(before.get('white_background', False)),
                        )
                        restored.image.name = image_name
                        restored.save(force_insert=True)

        ProductColorImg.objects.filter(pk__in=created.get('colorimg', [])).delete()
        batch.status = ProductImportBatch.STATUS_ROLLED_BACK
        batch.rolled_back_at = timezone.now()
        batch.rolled_back_by = user if user and user.is_authenticated else None
        batch.save()

        # Defense in depth: only unlink files no longer referenced by any row.
        safe_to_delete = [
            path for path in files
            if not ProductImage.objects.filter(image=path).exists()
            and not ProductColorImg.objects.filter(color_img=path).exists()
        ]

        def delete_files():
            for path in safe_to_delete:
                try:
                    default_storage.delete(path)
                except Exception:  # noqa: BLE001 - best effort
                    pass
        transaction.on_commit(delete_files)
    return batch
