"""
集中式字段级权限模块。

组名常量、每个组每个模型的可编辑字段白名单、价格字段清单，
以及 RoleFieldPermissionMixin。所有相关 ModelAdmin 和 Inline 都应继承此 mixin。

规则：
  - superuser：无限制
  - 老板：全部可编辑，但价格字段（PRICE_FIELDS）和已有 readonly_fields 除外
  - 仓库/客服：全部字段只读，除了该组白名单里的字段；多组时取并集
  - 不在任何已知组：全部字段只读（防止权限配置遗漏的账号意外修改数据）
"""

GROUP_BOSS = '老板'
GROUP_WAREHOUSE = '仓库'
GROUP_CS = '客服'

# 价格字段权限标识（通过 Product.can_edit_prices 控制）
# 每个 Admin/Inline 在 PRICE_FIELDS 类属性里列出本模型的价格字段
PRICE_PERM = 'Product.can_edit_prices'

# 优惠券规则权限（General.can_edit_coupon_rules）：可修改优惠券的使用规则
# （次数上限、最低金额、封顶、有效期、折扣）和订阅欢迎优惠券设置。
# 老板组默认拥有（见 setup_admin_groups）；客服/仓库没有 → 只读。
COUPON_RULES_PERM = 'General.can_edit_coupon_rules'

# 仓库/客服各模型的可编辑字段白名单
# key 格式：app_label.model_name（全小写，匹配 _meta.app_label + _meta.model_name）
EDITABLE_FIELDS = {
    GROUP_WAREHOUSE: {
        'order.orderinfo': {'order_status', 'shipping_company', 'tracking_number'},
        'product.productinstance': {'stock'},
    },
    GROUP_CS: {
        'order.orderinfo': {'order_status', 'refound_status', 'refound_amount',
                            'comment', 'issue_order'},
        'customer.customerinfo': {'in_blacklist', 'phone', 'first_name', 'last_name'},
        'product.productreview': {'status', 'rejection_reason'},
    },
}


class RoleFieldPermissionMixin:
    """
    在 get_readonly_fields 中注入角色字段权限。

    用法：
        class MyAdmin(RoleFieldPermissionMixin, admin.ModelAdmin):
            PRICE_FIELDS = ('price', 'reduced_price')
            ...
    """

    # 子类设置本模型/inline 的价格字段名列表
    PRICE_FIELDS = ()
    # 拥有其中【任意一个】权限即可编辑 PRICE_FIELDS（默认只有 can_edit_prices；
    # 优惠券 Admin 额外接受 can_edit_coupon_rules）
    PRICE_PERMS = (PRICE_PERM,)

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))

        if request.user.is_superuser:
            return readonly

        user_groups = set(request.user.groups.values_list('name', flat=True))
        recognized = user_groups & {GROUP_BOSS, GROUP_WAREHOUSE, GROUP_CS}

        # 价格字段保护（非 superuser 且无 can_edit_prices 权限）
        if not any(request.user.has_perm(p) for p in self.PRICE_PERMS):
            for f in self.PRICE_FIELDS:
                if f not in readonly:
                    readonly.append(f)

        if not recognized:
            # 不在任何已知组：一律只读
            for f in self._get_model_field_names():
                if f not in readonly:
                    readonly.append(f)
            return readonly

        if GROUP_BOSS in recognized and not (recognized - {GROUP_BOSS}):
            # 仅老板组：价格字段已保护，其余不限
            return readonly

        # 仓库 / 客服（可能同时在老板组，取并集）
        restricted = recognized - {GROUP_BOSS}
        if restricted:
            if GROUP_BOSS in recognized:
                # 老板 + 仓库/客服：老板权限优先，只保护价格字段
                return readonly

            model_key = (
                f"{self.model._meta.app_label.lower()}.{self.model._meta.model_name}"
            )
            editable: set = set()
            for group in restricted:
                editable |= EDITABLE_FIELDS.get(group, {}).get(model_key, set())

            for f in self._get_model_field_names():
                if f not in editable and f not in readonly:
                    readonly.append(f)

        return readonly

    def _get_model_field_names(self):
        """返回模型所有可编辑字段名（排除自动字段和只读关系字段）。"""
        result = []
        for f in self.model._meta.get_fields():
            if (hasattr(f, 'editable') and f.editable
                    and not getattr(f, 'auto_created', False)
                    and f.name != 'id'):
                result.append(f.name)
        return result
