from django.contrib import admin
from django.urls import reverse
from django.utils.html import format_html

from .models import *
# Register your models here.


@admin.register(PrescriptionInfo)
class PrescriptionInfoAdmin(admin.ModelAdmin):
    list_display = ('id', 'nickname', 'customer', 'created_at', 'archived_at')
    list_filter = ('archived_at',)


@admin.register(PrescriptionPrism)
class PrescriptionPrismAdmin(admin.ModelAdmin):
    list_display = ('id', 'prescription',
                    'horizontal_value_r', 'vertical_value_r')


@admin.register(PrescriptionUpload)
class PrescriptionUploadAdmin(admin.ModelAdmin):
    list_display = ('original_name', 'content_type', 'size_kb', 'customer',
                    'complete_sets_list', 'created_at', 'file_link')
    list_filter = ('content_type', 'created_at')
    search_fields = ('original_name', 'customer__email', 'id')
    readonly_fields = ('id', 'customer', 'original_name', 'content_type', 'size',
                       'created_at', 'file_link', 'preview')
    # No `file` field: it is in private storage with no URL. Staff open it
    # through the authenticated download view (file_link / preview).
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    @admin.display(description='大小')
    def size_kb(self, obj):
        return f"{obj.size / 1024:.0f} KB"

    @admin.display(description='购物车/订单')
    def complete_sets_list(self, obj):
        sets = list(obj.complete_sets.all()[:5])
        return ", ".join(
            f"#{s.id}" + (f"（订单 {s.order.order_number}）" if s.order_id else "")
            for s in sets) or "-"

    @admin.display(description='文件')
    def file_link(self, obj):
        if not obj.file:
            return "-"
        return format_html('<a href="{}" target="_blank" rel="noopener">下载</a>',
                           reverse('prescription-upload-file', args=[obj.pk]))

    @admin.display(description='预览')
    def preview(self, obj):
        if not obj.file or obj.is_pdf:
            return self.file_link(obj)
        return format_html('<a href="{0}" target="_blank" rel="noopener">'
                           '<img src="{0}" style="max-width:420px;max-height:420px"></a>',
                           reverse('prescription-upload-file', args=[obj.pk]))
