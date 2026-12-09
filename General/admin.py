from django.contrib import admin
from django.conf import settings
from django.utils.safestring import mark_safe

from Leoptique.admin_roles import RoleFieldPermissionMixin
from .models import Address, Coupon, ImageUpload, CurrencyConversion, FAQ, PageImage, NewsletterSubscriber, ContentCard


class CouponAdmin(RoleFieldPermissionMixin, admin.ModelAdmin):
    list_display = ('code', 'online', 'expire_date', 'created_at')
    search_fields = ('code', 'description')
    PRICE_FIELDS = (
        'frame_discount_amount', 'lens_discount_amount',
        'shipping_discount_amount', 'order_discount_amount',
    )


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


admin.site.register(Address)
admin.site.register(Coupon, CouponAdmin)
admin.site.register(ImageUpload, UploadImageAdmin)
admin.site.register(CurrencyConversion)
admin.site.register(FAQ, FAQAdmin)
admin.site.register(PageImage, PageImageAdmin)


class NewsletterSubscriberAdmin(admin.ModelAdmin):
    list_display = ('email', 'subscribed_at', 'is_active')
    list_filter = ('is_active',)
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
