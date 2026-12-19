from django.contrib import admin
from django.conf import settings
from django.utils.safestring import mark_safe

from django.db.models import Count, Q
from django.urls import reverse

from Leoptique.admin_roles import (
    COUPON_RULES_PERM, PRICE_PERM, RoleFieldPermissionMixin)
from .models import Address, Coupon, CouponRedemption, WelcomeCouponSettings, ImageUpload, CurrencyConversion, FAQ, PageImage, NewsletterSubscriber, ContentCard


class CouponRedemptionInline(admin.TabularInline):
    """已付款订单使用记录（只读）。"""
    model = CouponRedemption
    extra = 0
    can_delete = False
    fields = ('order', 'email', 'customer', 'discount_amount', 'created_at')
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class CouponUsageFilter(admin.SimpleListFilter):
    title = '使用情况'
    parameter_name = 'usage'

    def lookups(self, request, model_admin):
        return (
            ('welcome', '订阅欢迎券（个人专属）'),
            ('limited', '设置了次数上限'),
            ('exhausted', '总次数已用完'),
            ('unused', '尚未被使用'),
        )

    def queryset(self, request, queryset):
        from django.db.models import F
        v = self.value()
        if v == 'welcome':
            return queryset.filter(newsletter_subscriber__isnull=False)
        if v == 'limited':
            return queryset.filter(
                Q(usage_limit_total__isnull=False)
                | Q(usage_limit_per_customer__isnull=False))
        if v == 'exhausted':
            return queryset.filter(usage_limit_total__isnull=False).annotate(
                _n=Count('redemptions')).filter(_n__gte=F('usage_limit_total'))
        if v == 'unused':
            return queryset.annotate(_n=Count('redemptions')).filter(_n=0)
        return queryset


class CouponAdmin(RoleFieldPermissionMixin, admin.ModelAdmin):
    # 折扣金额：有 can_edit_prices 或 can_edit_coupon_rules 即可改
    PRICE_PERMS = (PRICE_PERM, COUPON_RULES_PERM)
    PRICE_FIELDS = (
        'frame_discount_amount', 'lens_discount_amount',
        'shipping_discount_amount', 'order_discount_amount',
    )
    # 新增的规则字段：只有 can_edit_coupon_rules（老板组 / 超级管理员）可改
    RULE_FIELDS = (
        'valid_from', 'min_order_amount', 'max_discount_amount',
        'usage_limit_total', 'usage_limit_per_customer', 'stackable_with_bogo',
    )
    list_display = ('code', 'online', 'valid_from', 'expire_date', 'used_count',
                    'usage_limit_total', 'usage_limit_per_customer',
                    'min_order_amount', 'is_welcome', 'created_at')
    list_filter = ('online', CouponUsageFilter)
    search_fields = ('code', 'description', 'newsletter_subscriber__email')
    inlines = [CouponRedemptionInline]
    fieldsets = (
        ('基本信息', {'fields': ('code', 'description', 'img_url', 'online')}),
        ('有效期', {'fields': ('valid_from', 'expire_date')}),
        ('折扣（类型 + 数值）', {
            'description': '四项折扣相互独立：镜架 / 镜片 / 运费 / 整个订单。'
                           '百分比填 0–100；固定金额填美元。不需要的留 0。',
            'fields': (
                ('frame_discount_type', 'frame_discount_amount'),
                ('lens_discount_type', 'lens_discount_amount'),
                ('shipping_discount_type', 'shipping_discount_amount'),
                ('order_discount_type', 'order_discount_amount'),
            )}),
        ('适用范围', {'fields': ('applied_product', 'valid_customer')}),
        ('使用限制', {
            'description': '次数只统计【已付款】订单；留空 = 不限制。退款/取消后不自动返还次数。',
            'fields': ('min_order_amount', 'max_discount_amount',
                       'usage_limit_total', 'usage_limit_per_customer',
                       'used_count')}),
        ('叠加', {'fields': ('stackable_with_bogo',)}),
        ('其他', {'fields': ('subscriber_email', 'created_at', 'updated_at')}),
    )
    base_readonly = ('used_count', 'subscriber_email', 'created_at', 'updated_at')

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_used=Count('redemptions', distinct=True))

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        for f in self.base_readonly:
            if f not in readonly:
                readonly.append(f)
        if not request.user.has_perm(COUPON_RULES_PERM):
            for f in self.RULE_FIELDS:
                if f not in readonly:
                    readonly.append(f)
        return readonly

    @admin.display(description='已使用次数（已付款）', ordering='_used')
    def used_count(self, obj):
        n = getattr(obj, '_used', None)
        return n if n is not None else (obj.redemptions.count() if obj.pk else 0)

    @admin.display(description='订阅欢迎券', boolean=True)
    def is_welcome(self, obj):
        return getattr(obj, 'newsletter_subscriber', None) is not None

    @admin.display(description='专属订阅邮箱')
    def subscriber_email(self, obj):
        sub = getattr(obj, 'newsletter_subscriber', None)
        return sub.email if sub else '-'


class CouponRedemptionAdmin(admin.ModelAdmin):
    """只读：优惠券使用台账（由付款流程自动写入，不可手工增删改）。"""
    list_display = ('coupon', 'order', 'email', 'customer', 'discount_amount', 'created_at')
    search_fields = ('coupon__code', 'email', 'order__order_number')
    list_filter = ('coupon',)
    list_select_related = ('coupon', 'order', 'customer')
    raw_id_fields = ('order', 'customer')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class WelcomeCouponSettingsAdmin(admin.ModelAdmin):
    """订阅欢迎优惠券设置（单例，只有一条记录）。
    只有拥有 General.can_edit_coupon_rules 的人（老板组 / 超级管理员）可以修改。"""
    list_display = ('__str__', 'is_enabled', 'discount_percent', 'validity_days',
                    'min_order_amount', 'max_discount_amount', 'scope', 'updated_at')
    fieldsets = (
        ('开关', {'fields': ('is_enabled', 'send_email')}),
        ('折扣', {'fields': ('discount_percent', 'scope', 'max_discount_amount')}),
        ('有效期与门槛', {'fields': ('validity_days', 'min_order_amount')}),
        ('优惠码', {'fields': ('code_prefix',)}),
        ('叠加', {'fields': ('stackable_with_bogo',)}),
        ('其他', {'fields': ('updated_at',)}),
    )
    readonly_fields = ('updated_at',)

    def has_add_permission(self, request):
        return (not WelcomeCouponSettings.objects.exists()
                and request.user.has_perm(COUPON_RULES_PERM)
                and super().has_add_permission(request))

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return (request.user.has_perm(COUPON_RULES_PERM)
                and super().has_change_permission(request, obj))

    def changelist_view(self, request, extra_context=None):
        # One record only: go straight to it.
        if self.has_view_or_change_permission(request):
            obj = WelcomeCouponSettings.load()
            from django.shortcuts import redirect
            return redirect(reverse(
                'admin:General_welcomecouponsettings_change', args=[obj.pk]))
        return super().changelist_view(request, extra_context)


class UploadImageAdmin(admin.ModelAdmin):
    list_display = ('title', 'image_url', 'created_at')

    def image_url(self, obj):
        if obj.image:
            return f'https://admin.eyelovewear.com{obj.image.url}'
        return None


class PageImageAdmin(admin.ModelAdmin):
    list_display = ('page', 'section', 'order')


class FAQAdmin(admin.ModelAdmin):
    list_display = ('title', 'sort_order', 'updated_at')
    list_editable = ('sort_order',)
    ordering = ('sort_order', 'id')
    search_fields = ('title', 'content')


class AddressAdmin(admin.ModelAdmin):
    """Address-book rows are editable; UNOWNED rows (customer empty) are the
    frozen ship-to snapshots of orders and are read-only here (and cannot be
    deleted while an order uses them). A genuine shipping correction is done
    deliberately on the order, not by rewriting history through this page."""
    list_display = ('full_name', 'address', 'city', 'country', 'customer')
    search_fields = ('full_name', 'address', 'post_code')
    list_filter = ()

    def get_readonly_fields(self, request, obj=None):
        names = [f.name for f in self.model._meta.fields]
        if obj is not None and obj.customer_id is None:
            return names
        return ()

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.customer_id is None:
            from Order.models import OrderInfo
            if OrderInfo.objects.filter(address=obj).exists():
                return False
        return super().has_delete_permission(request, obj)


admin.site.register(Address, AddressAdmin)
admin.site.register(Coupon, CouponAdmin)
admin.site.register(CouponRedemption, CouponRedemptionAdmin)
admin.site.register(WelcomeCouponSettings, WelcomeCouponSettingsAdmin)
admin.site.register(ImageUpload, UploadImageAdmin)
admin.site.register(CurrencyConversion)
admin.site.register(FAQ, FAQAdmin)
admin.site.register(PageImage, PageImageAdmin)


class NewsletterSubscriberAdmin(admin.ModelAdmin):
    list_display = ('email', 'subscribed_at', 'is_active', 'coupon', 'coupon_emailed_at')
    list_filter = ('is_active',)
    readonly_fields = ('coupon', 'coupon_emailed_at')
    search_fields = ('email',)
    ordering = ('-subscribed_at',)


admin.site.register(NewsletterSubscriber, NewsletterSubscriberAdmin)


class ContentCardAdmin(admin.ModelAdmin):
    list_display  = ('title', 'placement', 'sort_order', 'is_active',
                     'start_at', 'end_at', 'thumbnail')
    list_editable = ('sort_order', 'is_active')
    list_filter   = ('placement', 'is_active')
    search_fields = ('title', 'subtitle')
    ordering      = ('placement', 'sort_order', 'id')
    readonly_fields = ('thumbnail',)

    def thumbnail(self, obj):
        if obj.image:
            url = f'{settings.MEDIA_BASE_URL}{obj.image.url}'
            return mark_safe(f'<img src="{url}" style="max-height:60px;border-radius:4px;">')
        return '-'
    thumbnail.short_description = '预览'


admin.site.register(ContentCard, ContentCardAdmin)
