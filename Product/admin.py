from django import forms  # Admin 上传表单
from django.contrib import admin, messages  # admin + 消息提示
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse  # 类型注解
import mimetypes
import os
from django.template.response import TemplateResponse  # 渲染模板
from django.urls import path, reverse
from django.shortcuts import redirect  # 通用重定向
from django.utils.html import format_html
from django.utils.safestring import mark_safe  # 预览图片 HTML

from Leoptique.admin_roles import RoleFieldPermissionMixin
from .models import *  # noqa: F403
from .models import ProductImportBatch
from .highlights import (LINE_SEPARATOR, MAX_HIGHLIGHTS, format_highlight_lines,
                         parse_highlight_lines)
from .admin_create import ProductInfoCreateMixin, ProductInstanceCreateMixin


class HighlightsField(forms.CharField):
    """Edits ProductInfo.highlights as plain lines: "Title | short text".

    A plain JSON textarea would turn an empty box into null (and fail
    validation); here an empty box simply means "no highlights" -> [].
    """
    widget = forms.Textarea(attrs={'rows': 6, 'cols': 80})

    def prepare_value(self, value):
        if isinstance(value, list):
            return format_highlight_lines(value)
        return value

    def to_python(self, value):
        return parse_highlight_lines(super().to_python(value))


class ProductInfoAdminForm(forms.ModelForm):
    highlights = HighlightsField(
        required=False,
        label='卖点亮点',
        help_text=(f'每行一条，格式：标题 | 简短描述（上限 {MAX_HIGHLIGHTS} 条）。留空则隐藏卖点卡片。'))

    # string_size 在前台只展示，自动从尺寸推导；选填，空时 clean() 自动填充。
    string_size = forms.CharField(
        required=False,
        label='数值尺码',
        help_text='留空时自动按"镜片宽-鼻梁宽-腿长"推导（如 48-20-142）。',
    )
    category = forms.ChoiceField(
        choices=ProductInfo.CATEGORY_CHOICES,
        required=False,
        initial=ProductInfo.CATEGORY_OPTICAL,
        label='商品分类',
    )

    class Meta:
        model = ProductInfo
        fields = '__all__'

    def clean_category(self):
        return self.cleaned_data.get('category') or ProductInfo.CATEGORY_OPTICAL

    def clean(self):
        cleaned = super().clean()
        # 仅在 string_size 为空时才自动推导，不覆盖已有值
        if not cleaned.get('string_size'):
            lw = cleaned.get('lens_width')
            br = cleaned.get('bridge')
            tl = cleaned.get('temple_length')
            if lw is not None and br is not None and tl is not None:
                cleaned['string_size'] = f'{lw}-{br}-{tl}'
        return cleaned


class ProductImportForm(forms.Form):
    excel_file = forms.FileField(label="产品表（.xlsx）")
    images_zip_file = forms.FileField(
        label="图片 zip（选填）", required=False,
        help_text="每个 SKU 一个文件夹：&lt;SKU&gt;/01-front.jpg、02-…；tryon.png；色块放 _swatches/")
    retire = forms.ChoiceField(
        label="下架老产品", initial="none",
        choices=[("none", "不下架（表里已有的 SKU = 更新老产品）"),
                 ("auto", "下架所有 SKU 重复的老产品，作为新产品导入"),
                 ("list", "只下架下面这些型号的老产品")],
        widget=forms.RadioSelect,
        help_text="老产品的 SKU 改名为 <SKU>-V1 并下架；订单、评论、试戴图仍挂在老记录上。")
    retire_models = forms.CharField(label="型号（逗号分隔）", required=False)
    copy_tryon = forms.BooleanField(label="新 SKU 没有试戴图时，从同名老 SKU 复制", required=False,
                                    initial=True)

    def clean_excel_file(self):
        f = self.cleaned_data["excel_file"]
        if not f.name.lower().endswith(".xlsx"):
            raise forms.ValidationError("请上传 .xlsx 格式的 Excel")
        return f

    def clean_images_zip_file(self):
        f = self.cleaned_data.get("images_zip_file")
        if f and not f.name.lower().endswith(".zip"):
            raise forms.ValidationError("请上传 .zip 格式的图片压缩包")
        return f

    def options(self):
        return options_from(self.cleaned_data["retire"], self.cleaned_data.get("retire_models", ""),
                            self.cleaned_data.get("copy_tryon", False))


def options_from(mode, models, copy_tryon):
    from Product.services.product_import import Options
    if mode == "auto":
        retire = "auto"
    elif mode == "list":
        retire = tuple(m.strip() for m in (models or "").replace("，", ",").split(",") if m.strip())
    else:
        retire = ()
    return Options(retire=retire, copy_tryon=bool(copy_tryon))


class NoGenericImportMixin:
    """Drop the site-wide "Import from Excel" URL (Leoptique/admin_import.py):
    product data goes through the product importer only."""

    def get_urls(self):
        return [u for u in super().get_urls()
                if not (getattr(u, "name", "") or "").endswith("_import_xlsx")]


class ProductTagInline(admin.TabularInline):
    model = ProductTag.product.through  # M2M through 表


class ProductTagProductInline(admin.TabularInline):
    model = ProductTag.product.through
    extra = 1
    verbose_name = "产品（型号）"
    verbose_name_plural = "产品（型号）"
    autocomplete_fields = ["productinfo"]


# ---- Image inline helpers ----

def _thumb(obj, checkerboard=False):
    """Return an <img> tag for the inline preview (60 px thumbnail)."""
    if not obj or not obj.image:
        return '-'
    style = 'max-width:60px; max-height:60px; margin:2px;'
    if checkerboard:
        style += (' background:repeating-conic-gradient(#ddd 0% 25%,#fff 0% 50%)'
                  ' 0 0 / 12px 12px;')
    return mark_safe(f'<img src="{obj.image.url}" style="{style}">')


class _ImageFormBase(forms.ModelForm):
    alt = forms.CharField(
        required=False,
        label='Alt',
        help_text='留空时自动填"型号 颜色英文名"。',
    )

    class Meta:
        model = ProductImage
        fields = '__all__'


class _CarouselDetailForm(_ImageFormBase):
    image_type = forms.ChoiceField(
        choices=[('carousel', '轮播图'), ('detail', '详情图')],
        initial='carousel',
        label='类型',
    )


class _TryonMaskForm(_ImageFormBase):
    image_type = forms.ChoiceField(
        choices=[('tryon', '试戴图'), ('mask', '遮罩图')],
        initial='tryon',
        label='类型',
    )


class CarouselDetailImageInline(RoleFieldPermissionMixin, admin.TabularInline):
    """轮播图 / 详情图（carousel / detail）"""
    model = ProductImage
    form = _CarouselDetailForm
    extra = 1
    verbose_name = '轮播/详情图'
    verbose_name_plural = '轮播/详情图'
    readonly_fields = ['_preview']
    fields = ['image', 'alt', 'image_type', 'sort_order', 'white_background', '_preview']

    def get_queryset(self, request):
        return super().get_queryset(request).filter(
            image_type__in=['carousel', 'detail']
        )

    def _preview(self, obj):
        return _thumb(obj)
    _preview.short_description = '预览'

    @staticmethod
    def _fill_alt(obj):
        if not obj.alt and obj.productInstance_id:
            inst = obj.productInstance
            mn = inst.product.model_number if inst.product_id else ''
            raw = f'{mn} {inst.color_display_name}'.strip()
            obj.alt = raw[:100]


class TryonMaskImageInline(RoleFieldPermissionMixin, admin.TabularInline):
    """试戴图 / 遮罩图（tryon / mask）"""
    model = ProductImage
    form = _TryonMaskForm
    extra = 1
    verbose_name = '试戴/遮罩图'
    verbose_name_plural = '试戴/遮罩图'
    readonly_fields = ['_preview']
    fields = ['image', 'alt', 'image_type', 'sort_order', '_preview']

    def get_queryset(self, request):
        return super().get_queryset(request).filter(
            image_type__in=['tryon', 'mask']
        )

    def _preview(self, obj):
        return _thumb(obj, checkerboard=True)
    _preview.short_description = '预览'

    @staticmethod
    def _fill_alt(obj):
        if not obj.alt and obj.productInstance_id:
            inst = obj.productInstance
            mn = inst.product.model_number if inst.product_id else ''
            raw = f'{mn} {inst.color_display_name}'.strip()
            obj.alt = raw[:100]


# ---- ProductInstanceAdmin standalone form (Symptoms 1 & 2) ----

class ProductInstanceAdminForm(forms.ModelForm):
    slug = forms.SlugField(
        max_length=200,
        required=False,
        label='URL 别名',
        help_text='留空自动生成。已有 SKU 清空后仍保留原 slug（前台 URL 不变）。',
    )
    color_img = forms.ModelChoiceField(
        queryset=ProductColorImg.objects.all(),
        required=False,
        label='色块',
        help_text='如无色块可留空。',
    )

    class Meta:
        model = ProductInstance
        fields = '__all__'

    def clean_slug(self):
        slug = (self.cleaned_data.get('slug') or '').strip()
        if not slug:
            return None  # let model save() generate it; restore in clean() for existing
        return slug

    def clean(self):
        cleaned = super().clean()
        slug = cleaned.get('slug')
        if slug is None and self.instance.pk:
            # Existing SKU with slug cleared → preserve current DB slug (URL unchanged)
            cleaned['slug'] = self.instance.slug
        return cleaned


# ---- SKU inline (compact TabularInline) ----

class _ProductInstanceInlineForm(forms.ModelForm):
    # color_img 选填
    color_img = forms.ModelChoiceField(
        queryset=ProductColorImg.objects.all(),
        required=False,
        label='色块',
        help_text='如无色块可留空。',
    )

    class Meta:
        model = ProductInstance
        fields = '__all__'


class ProductInstanceInline(RoleFieldPermissionMixin, admin.TabularInline):
    model = ProductInstance
    form = _ProductInstanceInlineForm
    extra = 1
    show_change_link = True
    PRICE_FIELDS = ('price', 'reduced_price')
    # slug 自动生成，不在 inline 显示
    fields = ('sku', 'color_display_name', 'color_base_name',
              'stock', 'online', 'color_img', 'reduced_price', '_price_ro')
    readonly_fields = ('_price_ro',)

    def _price_ro(self, obj):
        return obj.price if obj.pk else '-'
    _price_ro.short_description = '原价（只读）'


class ProductInstanceAdmin(
    ProductInstanceCreateMixin,
    RoleFieldPermissionMixin,
    NoGenericImportMixin,
    admin.ModelAdmin,
):
    form = ProductInstanceAdminForm
    inlines = [CarouselDetailImageInline, TryonMaskImageInline]
    PRICE_FIELDS = ('price', 'reduced_price')

    @admin.display(description="型号")
    def get_model_number(self, obj):
        return obj.product.model_number if obj.product else "-"

    list_display = ["get_model_number", "sku", "online"]
    search_fields = ["sku", "product__model_number"]
    change_form_template = "product_admin/productinstance_change_form.html"

    def change_view(self, request, object_id, form_url='', extra_context=None):
        # ProductInstanceCreateMixin.change_view() sets copy_sku_url
        return super().change_view(request, object_id, form_url, extra_context)

    def delete_model(self, request, obj):
        from Order.models import CompleteSet, OrderLineItem
        if (CompleteSet.objects.filter(frame=obj).exists()
                or OrderLineItem.objects.filter(product=obj).exists()):
            self.message_user(
                request,
                f'SKU {obj.sku} 已有订单引用，不能删除。如需下架请将 online 改为否。',
                level=messages.ERROR,
            )
            return
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        from Order.models import CompleteSet, OrderLineItem
        blocked = set(
            CompleteSet.objects.filter(frame__in=queryset).values_list('frame_id', flat=True)
        ) | set(
            OrderLineItem.objects.filter(product__in=queryset).values_list('product_id', flat=True)
        )
        if blocked:
            self.message_user(
                request,
                f'{len(blocked)} 个 SKU 已有订单引用，本次批量删除已取消。如需下架请改为将 online 设为否。',
                level=messages.ERROR,
            )
            return
        queryset.delete()


class ProductInfoAdmin(
    ProductInfoCreateMixin,
    RoleFieldPermissionMixin,
    NoGenericImportMixin,
    admin.ModelAdmin,
):
    inlines = [ProductInstanceInline, ProductTagInline]  # 保留你原有 inline
    form = ProductInfoAdminForm  # highlights 用一行一条的文本框编辑
    PRICE_FIELDS = ('price', 'rmb_price')

    @admin.display(description="型号")
    def display_model_number(self, obj):
        return obj.model_number

    @admin.display(description="上架 SKU 数")
    def online_skus(self, obj):
        return obj.productInstance.filter(online=True).count()

    list_display = ["display_model_number", "name", "category", "price", "supplier", "online_skus", "created_at"]
    list_filter = ["category"]
    search_fields = ["model_number", "name"]

    change_list_template = "product_import/productinfo_change_list.html"  # 关键：指向你当前模板真实路径
    change_form_template = "product_admin/productinfo_change_form.html"

    def get_inline_instances(self, request, obj=None):
        inline_instances = super().get_inline_instances(request, obj)
        for inline_instance in inline_instances:
            if isinstance(inline_instance, ProductTagInline):
                inline_instance.verbose_name = "产品标签"
                inline_instance.verbose_name_plural = "产品标签"
        return inline_instances

    def get_urls(self):
        info = self.model._meta.app_label, self.model._meta.model_name
        view = self.admin_site.admin_view
        custom = [
            path("import/", view(self.import_view), name="%s_%s_import" % info),
            path("import/template/", view(self.import_template_view),
                 name="%s_%s_import_template" % info),
            path("import/<int:batch_id>/rollback/", view(self.import_rollback_view),
                 name="%s_%s_import_rollback" % info),
            path("import-legacy/", view(self.legacy_import_view),
                 name="%s_%s_import_legacy" % info),
            path("import-legacy/preview/<str:token>/<str:filename>",
                 view(self.legacy_import_preview_view),
                 name="%s_%s_import_legacy_preview" % info),
        ]
        # ProductInfoCreateMixin.get_urls() adds copy URL
        return custom + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["can_import_products"] = request.user.is_superuser
        return super().changelist_view(request, extra_context=extra_context)

    def change_view(self, request, object_id, form_url='', extra_context=None):
        # ProductInfoCreateMixin.change_view() injects copy_product_url
        # and also injects bulk_add link via extra_context below
        extra_context = extra_context or {}
        obj = self.get_object(request, object_id)
        if obj and self.has_add_permission(request):
            # Provide bulk-add URL referencing ProductInstance admin
            inst_info = (ProductInstance._meta.app_label, ProductInstance._meta.model_name)
            extra_context['bulk_add_colors_url'] = reverse(
                'admin:%s_%s_bulk_add_colors' % inst_info,
                args=[object_id],
            )
        return super().change_view(request, object_id, form_url, extra_context)

    def delete_model(self, request, obj):
        from Order.models import CompleteSet, OrderLineItem
        from Product.models import ProductReview
        has_orders = (
            CompleteSet.objects.filter(frame__product=obj).exists()
            or OrderLineItem.objects.filter(product__product=obj).exists()
        )
        has_reviews = ProductReview.objects.filter(product=obj).exists()
        if has_orders or has_reviews:
            reason = '已有订单引用' if has_orders else '已有评价引用'
            self.message_user(
                request,
                f'商品 {obj.model_number} {reason}，不能删除。请改为下架所有 SKU。',
                level=messages.ERROR,
            )
            return
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        from Order.models import CompleteSet, OrderLineItem
        from Product.models import ProductReview
        blocked_orders = set(
            CompleteSet.objects.filter(frame__product__in=queryset)
            .values_list('frame__product_id', flat=True)
        ) | set(
            OrderLineItem.objects.filter(product__product__in=queryset)
            .values_list('product__product_id', flat=True)
        )
        blocked_reviews = set(
            ProductReview.objects.filter(product__in=queryset)
            .values_list('product_id', flat=True)
        )
        blocked = blocked_orders | blocked_reviews
        if blocked:
            self.message_user(
                request,
                f'{len(blocked)} 个商品已有订单或评价引用，本次批量删除已取消。请改为下架所有 SKU。',
                level=messages.ERROR,
            )
            return
        queryset.delete()

    def _import_context(self, request, **kw):
        return {**self.admin_site.each_context(request), "opts": self.model._meta,
                "title": "导入产品（Excel + 图片 zip）",
                "recent_batches": ProductImportBatch.objects.all()[:10],
                "latest_batch": pi_latest_applied(), **kw}

    def import_view(self, request: HttpRequest) -> HttpResponse:
        """Two steps: "检查" runs the check and stores the upload (nothing
        written to the catalogue); "确认导入" re-checks the stored files and
        imports in one transaction. Superusers only."""
        if not request.user.is_superuser:
            raise PermissionDenied
        from Product.services import product_import as pi
        from Product.services.product_import import report, staging

        ctx = {}
        form = ProductImportForm()
        if request.method == "POST" and request.POST.get("action") == "apply":
            token = request.POST.get("token", "")
            found = staging.load(token)
            options = options_from(request.POST.get("retire"), request.POST.get("retire_models"),
                                   request.POST.get("copy_tryon") == "1")
            if found is None:
                messages.error(request, "上传的文件已过期或不存在，请重新上传检查")
                return redirect(".")
            folder, meta = found
            zip_path = folder / "images.zip"
            with open(folder / "excel.xlsx", "rb") as ef:
                zf = open(zip_path, "rb") if zip_path.is_file() else None
                try:
                    result = pi.check(ef, zf, options, excel_name=meta["excel_name"],
                                      zip_name=meta["zip_name"])
                    if result.ok:
                        batch = pi.apply(result, user=request.user)
                    else:
                        batch = None
                except ValueError as exc:
                    batch = None
                    messages.error(request, f"没有导入：{exc}")
                finally:
                    if zf:
                        zf.close()
            if batch is not None:
                staging.delete(token)
                messages.success(request, f"已导入（批次 #{batch.pk}）：{batch.summary}")
                return redirect(".")
            ctx.update(report=report.build(result), token=token, options=options)
        elif request.method == "POST":
            form = ProductImportForm(request.POST, request.FILES)
            if form.is_valid():
                excel = form.cleaned_data["excel_file"]
                zip_file = form.cleaned_data.get("images_zip_file")
                token = staging.save(excel, zip_file)
                found = staging.load(token)
                folder = found[0]
                options = form.options()
                with open(folder / "excel.xlsx", "rb") as ef:
                    zf = open(folder / "images.zip", "rb") if zip_file else None
                    try:
                        result = pi.check(ef, zf, options, excel_name=excel.name,
                                          zip_name=zip_file.name if zip_file else "")
                    finally:
                        if zf:
                            zf.close()
                ctx.update(report=report.build(result), token=token, options=options,
                           retire_mode=form.cleaned_data["retire"],
                           retire_models=form.cleaned_data.get("retire_models", ""),
                           copy_tryon=form.cleaned_data.get("copy_tryon"))
        return TemplateResponse(request, "product_import/import_products.html",
                                self._import_context(request, form=form, **ctx))

    def import_template_view(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied
        from Product.services.product_import.template import build_template
        response = HttpResponse(
            build_template(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = 'attachment; filename="ELW_product_import_template.xlsx"'
        return response

    def import_rollback_view(self, request, batch_id):
        if not request.user.is_superuser:
            raise PermissionDenied
        from Product.services import product_import as pi
        batch = ProductImportBatch.objects.filter(pk=batch_id).first()
        if batch is None:
            messages.error(request, "没有这个导入批次")
            return redirect("..")
        problems = pi.blockers(batch)
        if request.method == "POST" and not problems:
            try:
                pi.rollback_batch(batch, user=request.user)
            except pi.RollbackRefused as exc:
                messages.error(request, f"无法回滚：{exc}")
                return redirect(reverse("admin:Product_productinfo_import"))
            messages.success(request, f"批次 #{batch.pk} 已回滚")
            return redirect(reverse("admin:Product_productinfo_import"))
        items = batch.items.all()
        return TemplateResponse(request, "product_import/rollback.html", self._import_context(
            request, title=f"回滚导入批次 #{batch.pk}", batch=batch, problems=problems,
            counts={a: items.filter(action=a).count() for a in ("create", "update", "retire")}))

    def _legacy_choices_context(self):
        from django.apps import apps
        SupplierInfo = apps.get_model("Supplier", "SupplierInfo")
        return {
            "suppliers": list(SupplierInfo.objects.all().order_by("name")),
            "color_imgs": list(ProductColorImg.objects.all().order_by("title", "id")),
            "category_choices": ProductInfo.CATEGORY_CHOICES,
            "letter_size_choices": ProductInfo._meta.get_field("letter_size").choices,
            "gender_choices": ProductInfo._meta.get_field("gender").choices,
            "nosepad_choices": ProductInfo._meta.get_field("nose_pad").choices,
            "frame_style_choices": ProductInfo._meta.get_field("frame_style").choices,
            "color_base_choices": ProductInstance.COLOR_CHOICES,
            "material_tags": list(ProductTag.objects.filter(category="Material").order_by("name")),
            "shape_tags": list(ProductTag.objects.filter(category="Shape").order_by("name")),
        }

    def legacy_import_view(self, request: HttpRequest) -> HttpResponse:
        """Import products from legacy Leoptique /sku/add?... links. Superuser only."""
        if not request.user.is_superuser:
            raise PermissionDenied
        from Product.services.product_import import legacy

        ctx = {
            "title": "旧网站链接导入",
            "links_text": "",
            "errors": [],
            "preview": None,
            "token": "",
            "apply_result": None,
            "applied_batch": None,
        }

        if request.method == "POST":
            step = request.POST.get("step", "parse")
            if step == "apply":
                token = request.POST.get("token", "")
                try:
                    batch, result = legacy.apply_legacy_batch(token, request.POST, user=request.user)
                    ctx["applied_batch"] = batch
                    ctx["apply_result"] = result
                    messages.success(request, f"旧站链接导入完成（批次 #{batch.pk}）")
                except legacy.LegacyImportError as exc:
                    ctx["errors"] = exc.errors
                    ctx["preview"] = exc.preview
                    ctx["token"] = token
            else:
                raw_text = request.POST.get("links_text", "")
                uploaded = request.FILES.get("links_file")
                if not raw_text.strip() and uploaded:
                    raw_text = uploaded.read().decode("utf-8", errors="replace")
                ctx["links_text"] = raw_text
                try:
                    token, meta = legacy.stage_legacy_batch(raw_text, user_id=request.user.pk)
                    ctx["token"] = token
                    ctx["preview"] = meta
                except legacy.LegacyImportError as exc:
                    ctx["errors"] = exc.errors

        if ctx["preview"] is not None:
            ctx.update(self._legacy_choices_context())

        return TemplateResponse(
            request,
            "product_import/legacy_import.html",
            self._import_context(request, **ctx),
        )

    def legacy_import_preview_view(self, request: HttpRequest, token: str, filename: str) -> HttpResponse:
        """Serve staged legacy image thumbnails privately to the owning superuser."""
        if not request.user.is_superuser:
            raise PermissionDenied
        from Product.services.product_import import legacy

        if not filename or os.path.basename(filename) != filename or ".." in filename:
            raise Http404("Invalid filename")
        found = legacy.load_legacy_staging(token, request.user.pk)
        if found is None:
            raise Http404("Staged preview not found")
        folder, meta = found
        ctype = legacy.staged_preview_content_type(meta, filename)
        if not ctype:
            raise Http404("Preview image not found")
        path = (folder / "files" / filename).resolve()
        files_root = (folder / "files").resolve()
        if files_root not in path.parents or not path.is_file():
            raise Http404("Preview image not found")
        resp = HttpResponse(path.read_bytes(), content_type=ctype)
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Cache-Control"] = "private, max-age=300"
        return resp


def pi_latest_applied():
    from Product.services.product_import import latest_applied
    return latest_applied()


class ProductImportBatchAdmin(admin.ModelAdmin):
    list_display = ["id", "created_at", "created_by", "status", "original_filename",
                    "warning_count", "short_summary", "rollback_link"]
    readonly_fields = [f.name for f in ProductImportBatch._meta.fields]
    ordering = ["-id"]

    @admin.display(description="导入摘要")
    def short_summary(self, obj):
        s = obj.summary or {}
        return (f"新建 {s.get('models_create', 0)} 型号 / {s.get('skus_create', 0)} SKU，"
                f"更新 {s.get('models_update', 0)} / {s.get('skus_update', 0)}，"
                f"下架 {s.get('retire_skus', 0)} SKU")

    @admin.display(description="回滚")
    def rollback_link(self, obj):
        if obj.status != ProductImportBatch.STATUS_APPLIED:
            return "-"
        url = reverse("admin:Product_productinfo_import_rollback", args=[obj.pk])
        return format_html('<a href="{}">回滚…</a>', url)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        return {}

    def get_urls(self):
        return [u for u in super().get_urls()
                if not (getattr(u, "name", "") or "").endswith("_import_xlsx")]


class ProductColorImgAdmin(NoGenericImportMixin, admin.ModelAdmin):
    readonly_fields = ['color_image_preview']

    def color_image_preview(self, obj):
        return mark_safe(f'<img src="https://admin.eyelovewear.com{obj.color_img.url}" style="max-width: 300px; margin: 5px; border-style: solid;">')

    color_image_preview.short_description = '色块图预览'

    @admin.display(description="名称")
    def display_title(self, obj):
        return obj.title

    @admin.display(description="图片")
    def display_color_img(self, obj):
        if obj.color_img:
            return mark_safe(f'<img src="{obj.color_img.url}" width="40" height="40">')
        return "-"

    list_display = ["display_title", "display_color_img"]


class ProductTagAdmin(NoGenericImportMixin, admin.ModelAdmin):
    list_display = ["name", "category", "description"]
    inlines = [ProductTagProductInline]
    exclude = ["product"]


class ProductPromotionAdmin(NoGenericImportMixin, admin.ModelAdmin):
    @admin.display(description="促销类型")
    def display_promo_type(self, obj):
        return obj.get_promo_type_display()

    list_display = ["name", "code", "display_promo_type", "description"]


admin.site.register(ProductInfo, ProductInfoAdmin)
admin.site.register(ProductPromotion, ProductPromotionAdmin)
admin.site.register(ProductInstance, ProductInstanceAdmin)
# ProductReview is registered in Review/admin.py (moderation).
admin.site.register(ProductTag, ProductTagAdmin)
admin.site.register(ProductColorImg, ProductColorImgAdmin)
admin.site.register(ProductImportBatch, ProductImportBatchAdmin)
