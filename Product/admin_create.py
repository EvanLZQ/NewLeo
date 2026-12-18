"""
新建产品简化——自定义 Admin 视图和 URL mixin。

包含：
  - CopyProductForm / CopyProductMixin    （复制型号）
  - BulkAddColorsForm / BulkAddColorsMixin（批量添加颜色 SKU）
  - CopySkuForm / CopySkuMixin            （复制 SKU）

admin.py 只需导入三个 mixin 并加入继承链，对 admin.py 侵入最小。
"""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from .models import ProductInfo, ProductInstance

# ------------------------------------------------------------------ helpers

_COLOR_BASE_CHOICES = dict(ProductInstance.COLOR_CHOICES)   # {value: label}
_COLOR_BASE_VALUES_LOWER = {v.lower(): v for v in _COLOR_BASE_CHOICES}  # label_lower → value

# Standard 3-letter SKU color codes derived from actual data in this codebase
_COLOR_CODE_MAP = {
    'aqua':    'AQU',
    'black':   'BLK',
    'blue':    'BLU',
    'fuchsia': 'FLR',
    'gray':    'GRY',
    'green':   'GRE',
    'lime':    'LIM',
    'maroon':  'BRN',
    'navy':    'NAV',
    'olive':   'OLV',
    'orange':  'ORG',
    'purple':  'PUR',
    'red':     'RED',
    'silver':  'SLV',
    'teal':    'TEL',
    'white':   'CLR',
    'yellow':  'TOR',
}


def _suggest_copy_sku(source: 'ProductInstance') -> str:
    """Generate a non-conflicting ≤20-char SKU suggestion for copy-SKU view.

    Format: {model_prefix}-{color_code}-{NNN}
    model_prefix ≤ 12 chars → total ≤ 12+1+3+1+3 = 20 chars.
    """
    color_code = _COLOR_CODE_MAP.get(
        source.color_base_name,
        source.color_base_name[:3].upper(),
    )
    max_model_len = 12  # 20 − len('-XXX-NNN') = 12
    model_prefix = source.product.model_number[:max_model_len]
    prefix = f'{model_prefix}-{color_code}-'
    for seq in range(1, 1000):
        candidate = f'{prefix}{seq:03d}'
        if not ProductInstance.objects.filter(sku=candidate).exists():
            return candidate
    return f'{prefix}001'  # fallback: all 001-999 taken


def _admin_ctx(admin_obj, request, **extra):
    """Base context dict for all custom views."""
    return {**admin_obj.admin_site.each_context(request),
            "opts": admin_obj.model._meta,
            **extra}


# ============================================================ Copy ProductInfo


class CopyProductForm(forms.Form):
    model_number = forms.CharField(
        max_length=20,
        label='新型号编号',
        help_text='必须与所有现有型号不同。',
    )

    def clean_model_number(self):
        mn = self.cleaned_data['model_number'].strip()
        if ProductInfo.objects.filter(model_number=mn).exists():
            raise forms.ValidationError(
                f'型号 "{mn}" 已存在，请填写一个全新的型号编号。'
            )
        return mn


_COPY_PRODUCT_FIELDS = [
    'supplier_id', 'name', 'category', 'rmb_price', 'price', 'description',
    'letter_size', 'string_size', 'frame_weight', 'bifocal',
    'frame_width', 'lens_width', 'bridge', 'temple_length',
    'lens_height', 'upper_wearable_width', 'lower_wearable_width',
    'gender', 'nose_pad', 'frame_style',
    'pd_upper_range', 'pd_lower_range', 'highlights',
]


class ProductInfoCreateMixin:
    """Adds copy-product and get_urls() hooks to ProductInfoAdmin."""

    def get_urls(self):
        info = self.model._meta.app_label, self.model._meta.model_name
        view = self.admin_site.admin_view
        custom = [
            path('<int:pk>/copy/', view(self.copy_product_view),
                 name='%s_%s_copy' % info),
        ]
        return custom + super().get_urls()

    def change_view(self, request, object_id, form_url='', extra_context=None):
        extra_context = extra_context or {}
        obj = self.get_object(request, object_id)
        if obj and self.has_add_permission(request):
            info = self.model._meta.app_label, self.model._meta.model_name
            extra_context['copy_product_url'] = reverse(
                'admin:%s_%s_copy' % info, args=[object_id]
            )
        return super().change_view(request, object_id, form_url, extra_context)

    def copy_product_view(self, request, pk):
        source = get_object_or_404(ProductInfo, pk=pk)
        if not self.has_add_permission(request):
            raise PermissionDenied

        form = CopyProductForm(request.POST or None)
        if request.method == 'POST' and form.is_valid():
            new_mn = form.cleaned_data['model_number']
            kwargs = {f: getattr(source, f) for f in _COPY_PRODUCT_FIELDS
                      if hasattr(source, f)}
            kwargs['model_number'] = new_mn
            new_product = ProductInfo(**kwargs)
            new_product.save()
            # 复制标签（M2M）
            new_product.productTag.set(source.productTag.all())

            self.message_user(
                request,
                format_html(
                    '已创建新型号 <strong>{}</strong>（#{}），请在此继续填写并添加 SKU。',
                    new_mn, new_product.pk,
                ),
            )
            info = self.model._meta.app_label, self.model._meta.model_name
            return redirect(reverse('admin:%s_%s_change' % info, args=[new_product.pk]))

        ctx = _admin_ctx(self, request,
                         title=f'复制型号：{source.model_number}',
                         source=source,
                         form=form,
                         source_change_url=reverse(
                             'admin:%s_%s_change' % (
                                 self.model._meta.app_label,
                                 self.model._meta.model_name,
                             ),
                             args=[pk],
                         ))
        return TemplateResponse(request, 'product_admin/copy_product.html', ctx)


# ============================================================ Bulk add colors


class BulkAddColorsForm(forms.Form):
    lines = forms.CharField(
        widget=forms.Textarea(attrs={'rows': 12, 'cols': 80,
                                     'placeholder': 'Black and Gold, black, A01078-BLK-001\n'
                                                    'Crystal Blue, blue, A01078-BLU-001\n'
                                                    '…每行一种颜色，支持中英文逗号'}),
        label='颜色列表',
        help_text=mark_safe(
            '每行格式：<code>颜色英文名, 基础色, SKU</code>。'
            '支持中英文逗号，忽略空行。'
            '全部校验通过才创建，任何一行出错整批取消。<br>'
            'SKU 建议格式：<code>{型号}-颜色代码-序号</code>，例如 <code>A01001-BLK-001</code>。<br>'
            '基础色可选值：'
            + '、'.join(sorted(_COLOR_BASE_CHOICES.keys()))
        ),
    )


def _parse_bulk_lines(raw_text):
    """Parse textarea lines into list of (color_display_name, color_base_name, sku).

    Returns (rows, errors) where errors is a list of (line_no, message) tuples.
    """
    rows, errors, seen_skus = [], [], set()
    for i, line in enumerate(raw_text.splitlines(), start=1):
        line = line.replace('，', ',').strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(',')]
        if len(parts) != 3:
            errors.append((i, f'格式错误（需要 3 列，当前 {len(parts)} 列）：{line}'))
            continue
        color_name, base_color, sku = parts
        if not color_name:
            errors.append((i, '颜色英文名不能为空'))
            continue
        # Validate base color (case-insensitive)
        normalized = _COLOR_BASE_VALUES_LOWER.get(base_color.lower())
        if normalized is None:
            opts = '、'.join(sorted(_COLOR_BASE_CHOICES.keys()))
            errors.append((i, f'基础色 "{base_color}" 无效，可选值：{opts}'))
            continue
        if not sku:
            errors.append((i, 'SKU 不能为空'))
            continue
        if sku in seen_skus:
            errors.append((i, f'SKU "{sku}" 在本次输入中重复'))
            continue
        seen_skus.add(sku)
        rows.append((i, color_name, normalized, sku))
    return rows, errors


class ProductInstanceCreateMixin:
    """Adds bulk-add-colors and copy-SKU hooks to ProductInstanceAdmin."""

    # ---- URLs ----

    def get_urls(self):
        from Product.models import ProductInfo, ProductInstance  # noqa: local import
        pi_info = (ProductInfo._meta.app_label, ProductInfo._meta.model_name)
        inst_info = (ProductInstance._meta.app_label, ProductInstance._meta.model_name)
        view = self.admin_site.admin_view
        custom = [
            path('<int:product_pk>/bulk-add-colors/',
                 view(self.bulk_add_colors_view),
                 name='%s_%s_bulk_add_colors' % inst_info),
            path('<int:pk>/copy-sku/',
                 view(self.copy_sku_view),
                 name='%s_%s_copy' % inst_info),
        ]
        return custom + super().get_urls()

    # ---- change_view injection (copy-SKU button) ----

    def change_view(self, request, object_id, form_url='', extra_context=None):
        extra_context = extra_context or {}
        obj = self.get_object(request, object_id)
        if obj and self.has_add_permission(request):
            inst_info = (self.model._meta.app_label, self.model._meta.model_name)
            extra_context['copy_sku_url'] = reverse(
                'admin:%s_%s_copy' % inst_info, args=[object_id]
            )
        return super().change_view(request, object_id, form_url, extra_context)

    # ---- Bulk add colors ----

    def bulk_add_colors_view(self, request, product_pk):
        if not self.has_add_permission(request):
            raise PermissionDenied
        product = get_object_or_404(ProductInfo, pk=product_pk)
        form = BulkAddColorsForm(request.POST or None)
        errors = []
        rows = []

        if request.method == 'POST' and form.is_valid():
            rows, errors = _parse_bulk_lines(form.cleaned_data['lines'])
            if not errors:
                # Validate SKU uniqueness against database
                skus = [r[3] for r in rows]
                existing = set(
                    ProductInstance.objects.filter(sku__in=skus)
                    .values_list('sku', flat=True)
                )
                for lineno, _, _, sku in rows:
                    if sku in existing:
                        errors.append((lineno, f'SKU "{sku}" 已存在'))

            if not errors:
                from Product.utils import generate_unique_slug_batch
                taken_slugs: set = set()
                with transaction.atomic():
                    created = []
                    for _, color_name, base_color, sku in rows:
                        slug = generate_unique_slug_batch(sku, taken_slugs)
                        inst = ProductInstance(
                            product=product,
                            sku=sku,
                            slug=slug,
                            color_display_name=color_name,
                            color_base_name=base_color,
                            price=product.price,
                            reduced_price=0,
                            stock=0,
                            online=False,
                            color_img=None,
                        )
                        inst.save()
                        created.append(inst)

                self.message_user(
                    request,
                    f'已为型号 {product.model_number} 创建 {len(created)} 个 SKU。'
                    '已全部下架（online=False），库存=0，请逐个进入 SKU 页面上传图片后上架。',
                )
                info = (ProductInfo._meta.app_label, ProductInfo._meta.model_name)
                return redirect(
                    reverse('admin:%s_%s_change' % info, args=[product_pk])
                )

        inst_info = (self.model._meta.app_label, self.model._meta.model_name)
        ctx = _admin_ctx(self, request,
                         title=f'批量添加颜色 — {product.model_number}',
                         product=product,
                         form=form,
                         errors=errors,
                         parsed_rows=rows,
                         product_change_url=reverse(
                             'admin:%s_%s_change' % (
                                 ProductInfo._meta.app_label,
                                 ProductInfo._meta.model_name,
                             ),
                             args=[product_pk],
                         ),
                         bulk_add_url=reverse(
                             'admin:%s_%s_bulk_add_colors' % inst_info,
                             args=[product_pk],
                         ))
        return TemplateResponse(request, 'product_admin/bulk_add_colors.html', ctx)

    # ---- Copy SKU ----

    def copy_sku_view(self, request, pk):
        source = get_object_or_404(ProductInstance, pk=pk)
        if not self.has_add_permission(request):
            raise PermissionDenied

        suggested_sku = _suggest_copy_sku(source)
        form = CopySkuForm(
            request.POST or None,
            initial={
                'new_sku': suggested_sku,
                'color_display_name': source.color_display_name,
                'color_base_name': source.color_base_name,
            }
        )

        if request.method == 'POST' and form.is_valid():
            from Product.utils import generate_unique_slug
            new_sku = form.cleaned_data['new_sku']
            new_slug = generate_unique_slug(new_sku)
            new_inst = ProductInstance(
                product=source.product,
                sku=new_sku,
                slug=new_slug,
                color_display_name=form.cleaned_data['color_display_name'],
                color_base_name=form.cleaned_data['color_base_name'],
                description=source.description,
                price=source.price,
                reduced_price=source.reduced_price,
                stock=0,
                online=False,
                color_img=None,
            )
            new_inst.save()
            self.message_user(
                request,
                format_html(
                    '已创建 SKU <strong>{}</strong>（#{}），已下架，库存 0，请上传图片后上架。',
                    new_sku, new_inst.pk,
                ),
            )
            inst_info = (self.model._meta.app_label, self.model._meta.model_name)
            return redirect(reverse('admin:%s_%s_change' % inst_info, args=[new_inst.pk]))

        inst_info = (self.model._meta.app_label, self.model._meta.model_name)
        ctx = _admin_ctx(self, request,
                         title=f'复制 SKU：{source.sku}',
                         source=source,
                         suggested_sku=suggested_sku,
                         form=form,
                         source_change_url=reverse(
                             'admin:%s_%s_change' % inst_info, args=[pk]
                         ))
        return TemplateResponse(request, 'product_admin/copy_sku.html', ctx)


class CopySkuForm(forms.Form):
    new_sku = forms.CharField(
        max_length=20,
        label='新 SKU',
        help_text='全站唯一，建议格式：型号-颜色代码-序号，如 A01001-BLK-001',
    )
    color_display_name = forms.CharField(
        max_length=100,
        label='颜色英文名',
        help_text='如 Black and Gold',
    )
    color_base_name = forms.ChoiceField(
        choices=ProductInstance.COLOR_CHOICES,
        label='基础色',
    )

    def clean_new_sku(self):
        sku = self.cleaned_data['new_sku'].strip()
        if ProductInstance.objects.filter(sku=sku).exists():
            raise forms.ValidationError(f'SKU "{sku}" 已存在，请填写一个全新的 SKU。')
        return sku
