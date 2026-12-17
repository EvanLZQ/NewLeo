"""Execute a plan in one database transaction and record it as a batch.

Files are written to storage inside the transaction; if anything fails the
transaction rolls back and every file written so far is deleted.
"""
import os
from decimal import Decimal

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction

from Product.models import (ProductColorImg, ProductImage, ProductImportBatch,
                            ProductImportBatchItem as Item, ProductInfo, ProductInstance)

from .plan import Plan

# Fields whose old value is stored for rollback (JSON-friendly).
INFO_FIELDS = [f.attname for f in ProductInfo._meta.concrete_fields
               if f.name not in ('id', 'created_at', 'updated_at')]
INSTANCE_FIELDS = [f.attname for f in ProductInstance._meta.concrete_fields
                   if f.name not in ('id', 'created_at', 'updated_at')]


def _json(value):
    if isinstance(value, Decimal):
        return str(value)
    return value


def snapshot(obj, fields):
    return {f: _json(getattr(obj, f)) for f in fields}


def _safe(name):
    keep = ''.join(c if c.isalnum() or c in '-_.' else '-' for c in name)
    return keep.strip('-.') or 'file'


class _Writer:
    def __init__(self, batch):
        self.batch = batch
        self.written = []

    def save(self, folder, filename, data):
        path = default_storage.save(f'{folder}/import-{self.batch.pk}/{_safe(filename)}',
                                    ContentFile(data))
        self.written.append(path)
        return path

    def cleanup(self):
        for path in self.written:
            try:
                default_storage.delete(path)
            except Exception:  # noqa: BLE001 - best effort
                pass


def apply_plan(plan: Plan, zindex, *, user=None, excel_name='', excel_bytes=b'',
               zip_name='', zip_sha256='', warning_count=0) -> ProductImportBatch:
    writer = None
    try:
        with transaction.atomic():
            batch = ProductImportBatch.objects.create(
                created_by=user if user and user.is_authenticated else None,
                original_filename=excel_name[:255], zip_filename=zip_name[:255],
                zip_sha256=zip_sha256, options=plan.options.as_dict(),
                summary=plan.summary(), warning_count=warning_count)
            writer = _Writer(batch)
            if excel_bytes:
                path = writer.save('product_imports', excel_name or 'import.xlsx', excel_bytes)
                ProductImportBatch.objects.filter(pk=batch.pk).update(excel_file=path)
            _apply(plan, zindex, batch, writer)
    except BaseException:
        if writer is not None:
            writer.cleanup()
        raise
    batch.refresh_from_db()
    return batch


def _record(batch, kind, obj, action, label='', before=None, file=''):
    Item.objects.create(batch=batch, kind=kind, object_id=obj.pk, action=action,
                        label=str(label)[:100], before=before, file=file)


def _apply(plan, zindex, batch, writer):
    # 1. retire old products: rename SKUs/slugs, take offline
    for rp in plan.retire:
        for rn in rp.renames:
            inst = rn.instance
            before = {'sku': inst.sku, 'slug': inst.slug, 'online': inst.online}
            ProductInstance.objects.filter(pk=inst.pk).update(
                sku=rn.new_sku, slug=rn.new_slug, online=False)
            _record(batch, 'productinstance', inst, Item.ACTION_RETIRE,
                    f'{before["sku"]} -> {rn.new_sku}', before)

    # 2. new swatches
    swatches = {}
    for low, entry in plan.new_swatches.items():
        path = writer.save('product_color_images', entry.filename, zindex.read(entry))
        obj = ProductColorImg(title=plan.swatch_titles.get(low, entry.filename)[:100])
        obj.color_img.name = path
        obj.save()
        swatches[low] = obj
        _record(batch, 'colorimg', obj, Item.ACTION_CREATE, obj.title, file=path)

    for mp in plan.models:
        # 3. ProductInfo
        if mp.action == 'create':
            product = ProductInfo.objects.create(model_number=mp.group.model_number, **mp.values)
            _record(batch, 'productinfo', product, Item.ACTION_CREATE, product.model_number)
        else:
            product = mp.product
            if mp.changes or mp.tag_changes:
                before = {f: _json(old) for f, (old, _) in mp.changes.items()}
                before['_tags'] = {cat: [t.pk for t in product.productTag.all()
                                         if (t.category == cat) or
                                         (cat == 'other' and t.category not in ('Shape', 'Material'))]
                                   for cat in mp.tag_changes}
                for f, (_, new) in mp.changes.items():
                    setattr(product, f, new)
                product.save()
                _record(batch, 'productinfo', product, Item.ACTION_UPDATE,
                        product.model_number, before)
        # tags
        for cat, wanted in mp.tags.items():
            if mp.action != 'create' and cat not in mp.tag_changes:
                continue
            if cat != 'other':
                for tag in product.productTag.filter(category=cat):
                    if tag not in wanted:
                        tag.product.remove(product)
            for tag in wanted:
                tag.product.add(product)

        # 4. ProductInstance + images
        for sp in mp.skus:
            if sp.action == 'create':
                values = dict(sp.values)
                values['color_img'] = swatches.get(sp.swatch_file) if sp.swatch_file else sp.color_img
                inst = ProductInstance.objects.create(
                    product=product, sku=sp.row.sku, slug=sp.slug, price=product.price, **values)
                _record(batch, 'productinstance', inst, Item.ACTION_CREATE, inst.sku)
            else:
                inst = sp.instance
                if sp.changes:
                    before = {f: _json(getattr(inst, f if f != 'color_img' else 'color_img_id'))
                              for f in sp.changes}
                    if 'color_img' in before:
                        before['color_img_id'] = before.pop('color_img')
                    for f, (_, new) in sp.changes.items():
                        if f == 'color_img':
                            continue
                        setattr(inst, f, new)
                    if sp.set_color_img:
                        inst.color_img = (swatches.get(sp.swatch_file) if sp.swatch_file
                                          else sp.color_img)
                    inst.save()
                    _record(batch, 'productinstance', inst, Item.ACTION_UPDATE, inst.sku, before)
            for ip in sp.images:
                if ip.copy_from is not None:
                    with ip.copy_from.image.open('rb') as fh:
                        data = fh.read()
                    ext = os.path.splitext(ip.copy_from.image.name)[1] or '.png'
                    filename = f'tryon_{inst.sku}{ext}'
                else:
                    data = zindex.read(ip.entry)
                    ext = os.path.splitext(ip.entry.filename)[1].lower()
                    if ip.image_type == 'carousel':
                        filename = f'{inst.sku}-{ip.sort_order:02d}{ext}'
                    elif ip.image_type == 'detail':
                        filename = f'{inst.sku}-detail-{ip.sort_order:02d}{ext}'
                    else:
                        filename = f'{ip.image_type}_{inst.sku}{ext}'
                path = writer.save('product_images', filename, data)
                alt = f'{inst.sku} try-on' if ip.image_type == 'tryon' else f'{inst.sku}-img'
                wb = bool(ip.white_background) if ip.image_type in ('carousel', 'detail') else False
                img = ProductImage(productInstance=inst, image_type=ip.image_type,
                                   sort_order=ip.sort_order, alt=alt[:100],
                                   white_background=wb)
                img.image.name = path
                img.save()
                _record(batch, 'productimage', img, Item.ACTION_CREATE,
                        f'{inst.sku} {ip.image_type} {ip.sort_order}', file=path)
