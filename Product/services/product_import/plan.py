"""Compare the validated sheet (+ zip) with the database. Reads only.

Identity rules
--------------
* A colour is identified by its SKU. A model row whose SKUs already exist
  updates the ProductInfo those SKUs belong to; a model with no existing SKU
  creates a new ProductInfo, even if another record already uses the same
  model_number (the storefront shows the one with online SKUs, see
  ProductInfo.objects.current).
* "Retire" (option, off by default): an existing product that owns one of the
  sheet's SKUs, and was not itself created by an import, gets every SKU
  renamed to '<sku>-V1' (slug '-v1'), taken offline, and the sheet's rows
  become a brand-new product with the factory SKUs. Orders, reviews and
  try-on images keep pointing at the old record. Products created by an
  applied import are never retired, so re-running the same sheet with the
  same options is a no-op.
* Empty cells never change an existing value.
"""
import os
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional, Set

from django.apps import apps
from django.core.files.storage import default_storage
from django.db.models.functions import Lower
from django.utils.text import slugify

from Product.models import (ProductColorImg, ProductImage, ProductImportBatch,
                            ProductImportBatchItem, ProductInfo, ProductInstance, ProductTag)

from . import images as img_checks
from .issues import Issues
from .parse import ZipEntry, ZipIndex
from .schema import BY_KEY, MODEL_COLUMNS, SKU_COLUMNS, TAG_CATEGORY, TAGS
from .validate import ModelGroup, SkuRow, Validated

SKU_MAX = ProductInstance._meta.get_field('sku').max_length


@dataclass
class Options:
    retire: object = ()             # 'auto' or iterable of model numbers
    retire_suffix: str = '-V'       # '-V' -> -V1, -V2, ...
    copy_tryon: bool = True

    def wants_retire(self, model_number):
        if self.retire == 'auto':
            return True
        return model_number in set(self.retire or ())

    def as_dict(self):
        return {'retire': self.retire if self.retire == 'auto' else sorted(self.retire or ()),
                'retire_suffix': self.retire_suffix, 'copy_tryon': self.copy_tryon}


@dataclass
class RetireRename:
    instance: ProductInstance
    new_sku: str
    new_slug: str


@dataclass
class RetirePlan:
    product: ProductInfo
    renames: List[RetireRename] = field(default_factory=list)


@dataclass
class ImagePlan:
    image_type: str
    sort_order: int
    entry: Optional[ZipEntry] = None            # from the zip
    copy_from: Optional[ProductImage] = None    # try-on copied from a retired colour
    white_background: bool = False              # pure-white studio bg (carousel/detail only)


@dataclass
class SkuPlan:
    row: SkuRow
    action: str                                  # create / update / unchanged
    instance: Optional[ProductInstance] = None
    values: Dict[str, object] = field(default_factory=dict)        # field -> new value
    changes: Dict[str, tuple] = field(default_factory=dict)        # field -> (old, new)
    color_img: Optional[ProductColorImg] = None
    swatch_file: Optional[str] = None            # new swatch from the zip (lower filename)
    set_color_img: bool = False
    images: List[ImagePlan] = field(default_factory=list)
    slug: Optional[str] = None


@dataclass
class ModelPlan:
    group: ModelGroup
    action: str                                  # create / update / unchanged
    product: Optional[ProductInfo] = None
    values: Dict[str, object] = field(default_factory=dict)        # field -> new value
    changes: Dict[str, tuple] = field(default_factory=dict)
    tags: Dict[str, List[ProductTag]] = field(default_factory=dict)  # category -> wanted tags
    tag_changes: Dict[str, tuple] = field(default_factory=dict)      # category -> (old, new) names
    skus: List[SkuPlan] = field(default_factory=list)


@dataclass
class Plan:
    options: Options
    models: List[ModelPlan] = field(default_factory=list)
    retire: List[RetirePlan] = field(default_factory=list)
    new_swatches: Dict[str, ZipEntry] = field(default_factory=dict)    # lower filename -> entry
    swatch_titles: Dict[str, str] = field(default_factory=dict)

    def summary(self):
        s = {
            'models_create': sum(m.action == 'create' for m in self.models),
            'models_update': sum(m.action == 'update' for m in self.models),
            'models_unchanged': sum(m.action == 'unchanged' for m in self.models),
            'skus_create': 0, 'skus_update': 0, 'skus_unchanged': 0,
            'retire_products': len(self.retire),
            'retire_skus': sum(len(r.renames) for r in self.retire),
            'images_carousel': 0, 'images_detail': 0, 'images_tryon': 0, 'images_mask': 0,
            'tryon_copies': 0,
            'swatches_new': len(self.new_swatches),
            'skus_without_swatch': 0,
        }
        for m in self.models:
            for sp in m.skus:
                s[f'skus_{sp.action}'] += 1
                for ip in sp.images:
                    if ip.copy_from is not None:
                        s['tryon_copies'] += 1
                    else:
                        s[f'images_{ip.image_type}'] += 1
                if sp.action == 'create' and sp.color_img is None and not sp.swatch_file:
                    s['skus_without_swatch'] += 1
        return s


def _norm(name):
    return ''.join(str(name).lower().split())


def _created_by_import():
    return set(ProductImportBatchItem.objects.filter(
        batch__status=ProductImportBatch.STATUS_APPLIED, kind='productinfo',
        action=ProductImportBatchItem.ACTION_CREATE).values_list('object_id', flat=True))


def _same(old, new):
    if isinstance(new, Decimal):
        return old is not None and Decimal(old) == new
    return old == new


class _Builder:
    def __init__(self, validated: Validated, zindex: Optional[ZipIndex], options: Options,
                 issues: Issues):
        self.v, self.z, self.o, self.issues = validated, zindex, options, issues
        self.plan = Plan(options)
        Supplier = apps.get_model('Supplier', 'SupplierInfo')
        self.suppliers = {s.name: s for s in Supplier.objects.all()}
        self.tags = {}
        for tag in ProductTag.objects.all().order_by('id'):
            self.tags.setdefault((tag.category, _norm(tag.name)), tag)
        skus = [sr.sku for g in validated.models.values() for sr in g.skus]
        self.existing = {i.sku: i for i in
                         ProductInstance.objects.filter(sku__in=skus).select_related('product')}
        lower = {s.lower() for s in skus}
        self.case_clash = {
            i.sku.lower(): i.sku
            for i in ProductInstance.objects.annotate(_low=Lower('sku')).filter(_low__in=lower)
            if i.sku not in self.existing}
        self.import_created = _created_by_import()
        self.taken_skus: Set[str] = set()
        self.taken_slugs: Set[str] = set()
        self.freed_skus: Set[str] = set()
        self.freed_slugs: Set[str] = set()
        self.retired_by_sku: Dict[str, ProductInstance] = {}
        self.colour_imgs = list(ProductColorImg.objects.all().order_by('id'))

    # ---------------------------------------------------------------- retire
    def retire(self):
        seen = set()
        for model, group in self.v.models.items():
            owners = {}
            for sr in group.skus:
                inst = self.existing.get(sr.sku)
                if inst and inst.product_id and inst.product_id not in self.import_created:
                    owners[inst.product_id] = inst.product
            if not owners:
                if self.o.retire not in ('auto', None, ()) and model in set(self.o.retire):
                    self.issues.warning(group.first_row, 'model_number', model,
                                        '选了下架老产品，但这个型号的 SKU 都不在库里，无需下架')
                continue
            if not self.o.wants_retire(model):
                for pid, product in owners.items():
                    self.issues.warning(
                        group.first_row, 'model_number', model,
                        f'SKU 已属于线上产品 #{pid}（型号 {product.model_number}），将【更新】该产品。'
                        '如果要作为新产品导入、老产品下架，请勾选"下架老产品"')
                continue
            for pid, product in owners.items():
                if pid in seen:
                    continue
                seen.add(pid)
                if product.model_number != model:
                    self.issues.error(group.first_row, 'model_number', model,
                                      f'SKU 属于另一个型号 {product.model_number}（产品 #{pid}），不能下架')
                    continue
                self.plan.retire.append(self._retire_product(product, group.first_row))

    def _retire_product(self, product, row):
        rp = RetirePlan(product)
        all_skus = set(ProductInstance.objects.values_list('sku', flat=True))
        all_slugs = set(ProductInstance.objects.exclude(slug=None).values_list('slug', flat=True))
        for inst in product.productInstance.all().order_by('id'):
            n = 1
            while True:
                new_sku = f'{inst.sku}{self.o.retire_suffix}{n}'
                if new_sku not in all_skus and new_sku not in self.taken_skus:
                    break
                n += 1
            if len(new_sku) > SKU_MAX:
                self.issues.error(row, 'sku', inst.sku,
                                  f'下架改名后 {new_sku} 超过 {SKU_MAX} 字符')
            base = (inst.slug or slugify(inst.sku) or inst.sku.lower())
            new_slug = f'{base}{self.o.retire_suffix.lower()}{n}'
            while new_slug in all_slugs or new_slug in self.taken_slugs:
                n += 1
                new_slug = f'{base}{self.o.retire_suffix.lower()}{n}'
            self.taken_skus.add(new_sku)
            self.taken_slugs.add(new_slug)
            self.freed_skus.add(inst.sku)
            if inst.slug:
                self.freed_slugs.add(inst.slug)
            self.retired_by_sku[inst.sku] = inst
            rp.renames.append(RetireRename(inst, new_sku, new_slug))
            refs = self._references(inst)
            if refs:
                self.issues.warning(row, 'sku', inst.sku,
                                    f'老 SKU 下架改名为 {new_sku}；它还被 {refs} 引用（不会自动转给新 SKU）')
        return rp

    @staticmethod
    def _references(inst):
        out = []
        coupons = inst.coupons.count() if hasattr(inst, 'coupons') else 0
        promos = inst.productPromotion.count()
        if coupons:
            out.append(f'{coupons} 张优惠券')
        if promos:
            out.append(f'{promos} 个促销')
        return '、'.join(out)

    # ---------------------------------------------------------------- models
    def models(self):
        for model, group in self.v.models.items():
            live = [self.existing[sr.sku] for sr in group.skus
                    if sr.sku in self.existing and sr.sku not in self.freed_skus]
            for sr in group.skus:
                if sr.sku.lower() in self.case_clash:
                    self.issues.error(sr.row, 'sku', sr.sku,
                                      f'库里已有只差大小写的 SKU {self.case_clash[sr.sku.lower()]}')
            products = {i.product_id: i.product for i in live}
            if len(products) > 1:
                self.issues.error(group.first_row, 'sku', model,
                                  '这个型号的 SKU 分属不同的产品：'
                                  + ', '.join(f'#{p}' for p in products))
                continue
            product = next(iter(products.values()), None)
            if product is not None and product.model_number != model:
                self.issues.error(group.first_row, 'model_number', model,
                                  f'SKU 已属于型号 {product.model_number}（产品 #{product.pk}）')
                continue
            mp = ModelPlan(group, 'update' if product else 'create', product)
            self._model_values(mp)
            if product is None:
                self._warn_same_model_number(mp)
            for sr in group.skus:
                mp.skus.append(self._sku(mp, sr))
            if mp.action == 'update' and not mp.changes and not mp.tag_changes:
                mp.action = 'unchanged'
            self.plan.models.append(mp)

    def _warn_same_model_number(self, mp):
        retired = {r.product.pk for r in self.plan.retire}
        others = [p for p in ProductInfo.objects.filter(model_number=mp.group.model_number)
                  if p.pk not in retired and p.productInstance.filter(online=True).exists()]
        if others:
            self.issues.warning(
                mp.group.first_row, 'model_number', mp.group.model_number,
                f'库里已有同型号的在线产品 #{others[0].pk}；新建后前台显示有在线 SKU 的那条。'
                '如要替换，请勾选"下架老产品"')

    def _model_values(self, mp: ModelPlan):
        vals, row, product = mp.group.values, mp.group.first_row, mp.product
        creating = product is None
        for col in MODEL_COLUMNS:
            value = vals.get(col.key)
            if value is None:
                if creating and col.required:
                    self.issues.error(row, col.key, None, f'新产品必填：{col.zh}')
                continue
            if col.key == 'supplier':
                supplier = self.suppliers.get(value)
                if supplier is None:
                    near = [n for n in self.suppliers if n.lower() == value.lower()]
                    hint = f'（库里有相近的：{near[0]}）' if near else ''
                    self.issues.error(row, 'supplier', value, f'库里没有这个供应商{hint}')
                    continue
                self._set(mp, 'supplier_id', supplier.pk, product)
                continue
            if col.kind == TAGS:
                self._tags(mp, col, value)
                continue
            self._set(mp, col.field, value, product)
        if creating and vals.get('name') is None:
            self.issues.warning(row, 'name', None, '新产品没有英文款名（前台会显示空名）')
        parts = [mp.values.get(k, getattr(product, k, None) if product else None)
                 for k in ('lens_width', 'bridge', 'temple_length')]
        if all(p is not None for p in parts):
            self._set(mp, 'string_size', '-'.join(str(p) for p in parts), product)

    def _set(self, plan_obj, fieldname, value, current):
        if current is None:
            plan_obj.values[fieldname] = value
            return
        old = getattr(current, fieldname)
        if not _same(old, value):
            plan_obj.values[fieldname] = value
            plan_obj.changes[fieldname] = (old, value)

    def _tags(self, mp, col, names):
        row = mp.group.first_row
        wanted = []
        for name in names:
            if col.key in TAG_CATEGORY:
                tag = self.tags.get((TAG_CATEGORY[col.key], _norm(name)))
            else:
                hits = [t for (cat, n), t in self.tags.items()
                        if n == _norm(name) and cat not in TAG_CATEGORY.values()]
                tag = hits[0] if len(hits) == 1 else None
                if len(hits) > 1:
                    self.issues.error(row, col.key, name, '同名标签在多个分类里，无法确定')
                    continue
            if tag is None:
                allowed = sorted(t.name for (cat, _), t in self.tags.items()
                                 if cat == TAG_CATEGORY.get(col.key))
                hint = f'可选：{", ".join(allowed)}' if allowed else ''
                self.issues.error(row, col.key, name, f'库里没有这个标签。{hint}')
                continue
            if tag.name != name:
                self.issues.warning(row, col.key, name, f'按 "{tag.name}" 匹配')
            wanted.append(tag)
        key = TAG_CATEGORY.get(col.key, 'other')
        mp.tags[key] = wanted
        if mp.product is not None:
            if key == 'other':
                current = [t for t in mp.product.productTag.all()
                           if t.category not in TAG_CATEGORY.values()]
                missing = [t for t in wanted if t not in current]
                if missing:
                    mp.tag_changes[key] = ([t.name for t in current],
                                           [t.name for t in current + missing])
            else:
                current = list(mp.product.productTag.filter(category=key))
                if {t.pk for t in current} != {t.pk for t in wanted}:
                    mp.tag_changes[key] = (sorted(t.name for t in current),
                                           sorted(t.name for t in wanted))

    # ------------------------------------------------------------------ skus
    def _sku(self, mp: ModelPlan, sr: SkuRow) -> SkuPlan:
        inst = self.existing.get(sr.sku)
        if inst is not None and sr.sku in self.freed_skus:
            inst = None
        sp = SkuPlan(sr, 'update' if inst else 'create', inst)
        for col in SKU_COLUMNS:
            value = sr.values.get(col.key)
            if col.field is None:
                continue
            if value is None:
                if inst is None and col.required:
                    self.issues.error(sr.row, col.key, None, f'新 SKU 必填：{col.zh}')
                continue
            self._set(sp, col.field, value, inst)
        if inst is None:
            sp.values.setdefault('online', False)
            sp.values.setdefault('reduced_price', Decimal('0'))
            sp.slug = self._slug(sr.sku)
        self._swatch(sp, sr)
        if self.z is not None:
            self._images(sp, sr)
        elif inst is None:
            self._tryon_copy(sp, sr, has_zip_tryon=False)
        if sp.action == 'update' and not sp.changes and not sp.images and not sp.set_color_img:
            sp.action = 'unchanged'
        return sp

    def _slug(self, sku):
        base = slugify(sku) or sku.lower()
        taken = set(ProductInstance.objects.filter(slug__startswith=base)
                    .values_list('slug', flat=True)) - self.freed_slugs
        taken |= self.taken_slugs
        slug, n = base, 2
        while slug in taken:
            slug = f'{base}-{n}'
            n += 1
        self.taken_slugs.add(slug)
        return slug

    def _swatch(self, sp: SkuPlan, sr: SkuRow):
        name = sr.values.get('swatch')
        colour = sr.values.get('color_display_name')
        if name:
            low = name.lower()
            existing = next((c for c in self.colour_imgs
                             if c.color_img and os.path.basename(c.color_img.name).lower() == low), None)
            if existing is not None:
                target = existing
            elif self.z is not None and low in self.z.swatches:
                self.plan.new_swatches.setdefault(low, self.z.swatches[low])
                self.plan.swatch_titles.setdefault(low, colour or os.path.splitext(name)[0])
                sp.swatch_file, target = low, None
            else:
                self.issues.error(sr.row, 'swatch', name, 'zip 的 _swatches/ 里没有这个文件，库里也没有')
                return
            # target None = a new swatch from the zip: always a change (comparing
            # None with an empty color_img_id used to skip it, leaving the new
            # swatch unused and the SKU without one)
            if (sp.instance is None or target is None
                    or sp.instance.color_img_id != target.pk):
                sp.color_img, sp.set_color_img = target, True
                if sp.instance is not None:
                    sp.changes['color_img'] = (sp.instance.color_img_id, target.pk if target else name)
            return
        if sp.instance is None and colour:
            hits = [c for c in self.colour_imgs if c.title.lower() == colour.lower()]
            if hits:
                sp.color_img, sp.set_color_img = hits[0], True
                if len(hits) > 1:
                    self.issues.warning(sr.row, 'swatch', colour,
                                        f'有 {len(hits)} 个同名色块，用了 #{hits[0].pk}')
            else:
                self.issues.warning(sr.row, 'swatch', colour,
                                    '没有色块（前台会用基础色纯色圆点）')

    def _images(self, sp: SkuPlan, sr: SkuRow):
        folder = sr.sku
        files = self.z.skus.get(folder)
        if files is None and sr.sku.lower() in self.z.folder_case:
            folder = self.z.folder_case[sr.sku.lower()]
            files = self.z.skus[folder]
            self.issues.warning(sr.row, 'zip', folder, '文件夹名和 SKU 大小写不同')
        if files is None:
            if sp.instance is None:
                self.issues.warning(sr.row, 'zip', sr.sku, '新 SKU 在 zip 里没有图片文件夹')
            self._tryon_copy(sp, sr, has_zip_tryon=False)
            return
        existing_types = set()
        if sp.instance is not None:
            existing_types = set(sp.instance.productImage.values_list('image_type', flat=True))
        if files.carousel or files.detail:
            if 'carousel' in existing_types:
                self.issues.warning(sr.row, 'zip', folder, '这个 SKU 已有产品图，v1 不替换，zip 里的图已跳过')
            else:
                if 1 not in files.carousel:
                    self.issues.warning(sr.row, 'zip', folder, '没有 01 正面图（镜片染色用第一张）')
                for order, entry in sorted(files.carousel.items()):
                    info = self._check(sr, entry)
                    if info is None:
                        continue
                    if order == min(files.carousel):
                        for msg in img_checks.front_warnings(info):
                            self.issues.warning(sr.row, 'zip', entry.name, msg)
                    elif info['width'] < img_checks.MIN_WIDTH:
                        self.issues.warning(sr.row, 'zip', entry.name,
                                            f'分辨率偏低（{info["width"]}×{info["height"]}）')
                    sp.images.append(ImagePlan(
                        'carousel', order, entry,
                        white_background=bool(info.get('white_background', False)),
                    ))
                for order, entry in sorted(files.detail.items()):
                    detail_info = self._check(sr, entry)
                    if detail_info is not None:
                        sp.images.append(ImagePlan(
                            'detail', order, entry,
                            white_background=bool(detail_info.get('white_background', False)),
                        ))
        elif sp.instance is None:
            self.issues.warning(sr.row, 'zip', folder, '新 SKU 没有产品图')
        for kind in ('tryon', 'mask'):
            entry = getattr(files, kind)
            if entry is None:
                continue
            if kind in existing_types:
                self.issues.warning(sr.row, 'zip', entry.name, f'这个 SKU 已有 {kind} 图，已跳过')
                continue
            info = self._check(sr, entry)
            if info is None:
                continue
            if kind == 'tryon' and not info['alpha']:
                self.issues.error(sr.row, 'zip', entry.name, '试戴图必须是透明背景（PNG/WebP 带透明通道）')
                continue
            sp.images.append(ImagePlan(kind, 0, entry))
        self._tryon_copy(sp, sr, has_zip_tryon=files.tryon is not None)

    def _check(self, sr, entry):
        info, error = img_checks.inspect(self.z.read(entry))
        if error:
            self.issues.error(sr.row, 'zip', entry.name, error)
        return info

    def _tryon_copy(self, sp, sr, has_zip_tryon):
        if not self.o.copy_tryon or sp.instance is not None or has_zip_tryon:
            return
        old = self.retired_by_sku.get(sr.sku)
        if old is None:
            return
        tryon = old.productImage.filter(image_type='tryon').exclude(image='').order_by('id').first()
        if tryon is None:
            return
        if not default_storage.exists(tryon.image.name):
            self.issues.warning(sr.row, 'zip', tryon.image.name,
                                f'老 SKU 的试戴图文件不存在，无法复制（{old.sku}）')
            return
        sp.images.append(ImagePlan('tryon', 0, copy_from=tryon))

    def unmatched_folders(self):
        if self.z is None:
            return
        wanted = {sr.sku.lower() for g in self.v.models.values() for sr in g.skus}
        for folder in sorted(self.z.skus):
            if folder.lower() not in wanted:
                self.issues.warning(None, 'zip', folder, 'zip 里有这个文件夹，但表里没有这个 SKU，已忽略')

    def build(self):
        self.retire()
        self.models()
        self.unmatched_folders()
        return self.plan


def build_plan(validated: Validated, zindex: Optional[ZipIndex], options: Options,
               issues: Issues) -> Plan:
    return _Builder(validated, zindex, options, issues).build()


def column_label(key):
    col = BY_KEY.get(key)
    return f'{key}（{col.zh}）' if col else key
