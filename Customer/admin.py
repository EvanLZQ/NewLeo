from django.contrib import admin

from Leoptique.admin_roles import RoleFieldPermissionMixin
from .models import CustomerInfo, CustomerMessage, CustomerNotification

# 非 superuser 不可编辑的账号安全字段
_SECURITY_FIELDS = (
    'is_superuser', 'is_staff', 'groups', 'user_permissions',
    'password', 'last_login',
)


class CustomerAdmin(RoleFieldPermissionMixin, admin.ModelAdmin):
    list_display = ('username', 'full_name', 'phone', 'is_staff', 'in_blacklist')
    search_fields = ('username', 'first_name', 'last_name', 'phone')
    list_filter = ('is_staff', 'is_superuser', 'in_blacklist')
    PRICE_FIELDS = ()

    @admin.display(description='姓名')
    def full_name(self, obj):
        return obj.full_name

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser:
            # Security fields are hidden entirely via get_exclude; remove them
            # from readonly so they don't re-appear as readonly divs through
            # the get_fields() path (which appends readonly_fields to fields).
            for f in _SECURITY_FIELDS:
                if f in readonly:
                    readonly.remove(f)
        return readonly

    def get_exclude(self, request, obj=None):
        exclude = list(super().get_exclude(request, obj) or [])
        if not request.user.is_superuser:
            for f in _SECURITY_FIELDS:
                if f not in exclude:
                    exclude.append(f)
        return exclude

    def has_change_permission(self, request, obj=None):
        # 非 superuser 不能编辑 superuser 账号（防提权）
        if obj is not None and obj.is_superuser and not request.user.is_superuser:
            return False
        return super().has_change_permission(request, obj)

    def has_view_permission(self, request, obj=None):
        # 非 superuser 不能查看 superuser 账号（防止看到密码哈希等敏感信息）
        if obj is not None and obj.is_superuser and not request.user.is_superuser:
            return False
        return super().has_view_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        # 不允许通过 Admin 删除客户账号（使用 is_active=False 代替）
        return request.user.is_superuser


class CustomerMessageAdmin(RoleFieldPermissionMixin, admin.ModelAdmin):
    list_display = ('customer', 'subject', 'sent_at', 'read_at', 'message_from')
    PRICE_FIELDS = ()


class CustomerNotificationAdmin(RoleFieldPermissionMixin, admin.ModelAdmin):
    list_display = ('customer', 'title', 'created_at')
    PRICE_FIELDS = ()


admin.site.register(CustomerInfo, CustomerAdmin)
# ShoppingCart and WishList are hidden from admin (no standalone admin value).
admin.site.register(CustomerNotification, CustomerNotificationAdmin)
admin.site.register(CustomerMessage, CustomerMessageAdmin)
