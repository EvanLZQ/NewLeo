"""
幂等创建三个后台权限组：老板、仓库、客服。可重复运行。

运行方式：
    python manage.py setup_admin_groups

部署说明：
    1. 先执行 manage.py migrate
    2. 再执行本命令（会建组、设权限、创建 can_edit_prices 自定义权限）
    3. 在 Admin > Users 页面把员工账号加到对应组，并打开 is_staff
    4. 优惠券规则权限 General.can_edit_coupon_rules 默认授予老板组（客服只读）
    5. 价格字段权限（can_edit_prices）默认不分配给任何组，如需授权请通过 Admin > 用户 单独赋权

组名对照（内部代号 → 中文组名）：
    老板 (boss) = 老板
    仓库 (warehouse) = 仓库
    客服 (customer_service) = 客服
"""
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = '幂等创建三个后台权限组：老板、仓库、客服。可重复运行。'

    def handle(self, *args, **options):
        self._ensure_price_perm()

        boss, _      = Group.objects.get_or_create(name='老板')
        warehouse, _ = Group.objects.get_or_create(name='仓库')
        cs, _        = Group.objects.get_or_create(name='客服')

        boss.permissions.set(self._boss_perms())
        warehouse.permissions.set(self._warehouse_perms())
        cs.permissions.set(self._cs_perms())

        self.stdout.write(self.style.SUCCESS(
            '权限组设置完成：老板 / 仓库 / 客服 已更新。'
        ))

    # ── 自定义权限 ────────────────────────────────────────────────────────────

    def _ensure_price_perm(self):
        from Product.models import ProductInfo
        ct = ContentType.objects.get_for_model(ProductInfo)
        perm, created = Permission.objects.get_or_create(
            codename='can_edit_prices',
            content_type=ct,
            defaults={'name': '可修改价格字段'},
        )
        if created:
            self.stdout.write('  已创建自定义权限：Product.can_edit_prices')
        return perm

    # ── 权限收集辅助 ──────────────────────────────────────────────────────────

    def _perms(self, *specs):
        """
        specs: list of (app_label, codename) tuples.
        跳过不存在的权限（app 未安装或迁移未跑）。
        """
        result = []
        for app_label, codename in specs:
            try:
                p = Permission.objects.get(
                    content_type__app_label=app_label,
                    codename=codename,
                )
                result.append(p)
            except Permission.DoesNotExist:
                self.stderr.write(
                    f'  [警告] 权限不存在，跳过：{app_label}.{codename}'
                )
        return result

    # ── 老板组权限 ────────────────────────────────────────────────────────────

    def _boss_perms(self):
        """
        老板：全部业务 app 的 view/add/change；
        ProductReview / Blog / FAQ / Coupon 等可删；
        不能删 ProductInfo / ProductInstance / ProductImage / ProductColorImg；
        不能删订单、订单行、支付；
        不能动 auth.Group/Permission、oauth2_provider、social_django、sites；
        不给 can_edit_prices；不给 import_price_table / activate_version。
        """
        specs = [
            # ── Product ───────────────────────────────────────────────────────
            ('Product', 'view_productinfo'),
            ('Product', 'add_productinfo'),
            ('Product', 'change_productinfo'),
            # delete_productinfo → 不给
            ('Product', 'view_productinstance'),
            ('Product', 'add_productinstance'),
            ('Product', 'change_productinstance'),
            # delete_productinstance → 不给
            ('Product', 'view_productimage'),
            ('Product', 'add_productimage'),
            ('Product', 'change_productimage'),
            # delete_productimage → 不给
            ('Product', 'view_productcolorimg'),
            ('Product', 'add_productcolorimg'),
            ('Product', 'change_productcolorimg'),
            # delete_productcolorimg → 不给
            ('Product', 'view_productreview'),
            ('Product', 'add_productreview'),
            ('Product', 'change_productreview'),
            ('Product', 'delete_productreview'),
            ('Product', 'view_producttag'),
            ('Product', 'add_producttag'),
            ('Product', 'change_producttag'),
            ('Product', 'delete_producttag'),
            ('Product', 'view_productpromotion'),
            ('Product', 'add_productpromotion'),
            ('Product', 'change_productpromotion'),
            ('Product', 'delete_productpromotion'),
            ('Product', 'view_productimportbatch'),
            # ProductImportBatch add/change/delete → 不给（superuser 专用）

            # ── Order ─────────────────────────────────────────────────────────
            ('Order', 'view_orderinfo'),
            # add_orderinfo → 不给（由 Admin 的 has_add_permission 拦截）
            ('Order', 'change_orderinfo'),
            # delete_orderinfo → 不给
            ('Order', 'view_completeset'),
            ('Order', 'view_orderpayment'),
            ('Order', 'view_orderlineitem'),

            # ── Customer ──────────────────────────────────────────────────────
            ('Customer', 'view_customerinfo'),
            ('Customer', 'add_customerinfo'),
            ('Customer', 'change_customerinfo'),
            # delete_customerinfo → 不给
            ('Customer', 'view_customermessage'),
            ('Customer', 'add_customermessage'),
            ('Customer', 'change_customermessage'),
            ('Customer', 'view_customernotification'),
            ('Customer', 'add_customernotification'),
            ('Customer', 'change_customernotification'),

            # ── General ───────────────────────────────────────────────────────
            ('General', 'view_coupon'),
            ('General', 'add_coupon'),
            ('General', 'change_coupon'),
            ('General', 'delete_coupon'),
            ('General', 'view_currencyconversion'),
            ('General', 'add_currencyconversion'),
            ('General', 'change_currencyconversion'),
            ('General', 'delete_currencyconversion'),
            ('General', 'view_faq'),
            ('General', 'add_faq'),
            ('General', 'change_faq'),
            ('General', 'delete_faq'),
            ('General', 'view_address'),
            ('General', 'view_pageimage'),
            ('General', 'add_pageimage'),
            ('General', 'change_pageimage'),
            ('General', 'delete_pageimage'),
            ('General', 'view_imageupload'),
            ('General', 'add_imageupload'),
            ('General', 'change_imageupload'),
            ('General', 'delete_imageupload'),
            ('General', 'view_newslettersubscriber'),
            # 优惠券规则：使用次数/最低金额/封顶/有效期/折扣 + 订阅欢迎券设置
            ('General', 'can_edit_coupon_rules'),
            ('General', 'view_couponredemption'),   # 使用台账：只读
            ('General', 'view_welcomecouponsettings'),
            ('General', 'change_welcomecouponsettings'),  # 单例：不给 add/delete

            # ── Prescription ──────────────────────────────────────────────────
            ('Prescription', 'view_prescriptioninfo'),
            ('Prescription', 'add_prescriptioninfo'),
            ('Prescription', 'change_prescriptioninfo'),

            # ── lens_workflow（非价格字段：名称/排序/启用）──────────────────────
            ('lens_workflow', 'view_lenstype'),
            ('lens_workflow', 'add_lenstype'),
            ('lens_workflow', 'change_lenstype'),
            ('lens_workflow', 'view_lensfunctionpath'),
            ('lens_workflow', 'add_lensfunctionpath'),
            ('lens_workflow', 'change_lensfunctionpath'),
            ('lens_workflow', 'view_lensindexoption'),
            ('lens_workflow', 'add_lensindexoption'),
            ('lens_workflow', 'change_lensindexoption'),
            ('lens_workflow', 'view_lenscoloroption'),
            ('lens_workflow', 'add_lenscoloroption'),
            ('lens_workflow', 'change_lenscoloroption'),
            ('lens_workflow', 'view_lenscoating'),
            ('lens_workflow', 'add_lenscoating'),
            ('lens_workflow', 'change_lenscoating'),
            ('lens_workflow', 'view_lensreaderstrength'),
            ('lens_workflow', 'add_lensreaderstrength'),
            ('lens_workflow', 'change_lensreaderstrength'),
            ('lens_workflow', 'view_lensindexrecommendationrule'),
            ('lens_workflow', 'add_lensindexrecommendationrule'),
            ('lens_workflow', 'change_lensindexrecommendationrule'),
            ('lens_workflow', 'view_lenspriceblock'),
            ('lens_workflow', 'view_lenspricecell'),
            ('lens_workflow', 'view_lenspriceimport'),
            ('lens_workflow', 'view_lensline'),
            ('lens_workflow', 'add_lensline'),
            ('lens_workflow', 'change_lensline'),
            ('lens_workflow', 'view_pricetableversion'),
            ('lens_workflow', 'view_priceblock'),
            ('lens_workflow', 'view_lenspricingsettings'),
            ('lens_workflow', 'add_lenspricingsettings'),
            ('lens_workflow', 'change_lenspricingsettings'),
            # import_price_table / activate_version → 不给任何组

            # ── Accessory ─────────────────────────────────────────────────────
            ('Accessory', 'view_accessoryinfo'),
            ('Accessory', 'add_accessoryinfo'),
            ('Accessory', 'change_accessoryinfo'),

            # ── Supplier ──────────────────────────────────────────────────────
            ('Supplier', 'view_supplierinfo'),
            ('Supplier', 'add_supplierinfo'),
            ('Supplier', 'change_supplierinfo'),
            ('Supplier', 'delete_supplierinfo'),

            # ── Blog ──────────────────────────────────────────────────────────
            ('Blog', 'view_bloginfo'),
            ('Blog', 'add_bloginfo'),
            ('Blog', 'change_bloginfo'),
            ('Blog', 'delete_bloginfo'),

            # ── Review ────────────────────────────────────────────────────────
            ('Review', 'view_reviewinvite'),
        ]
        return self._perms(*specs)

    # ── 仓库组权限 ────────────────────────────────────────────────────────────

    def _warehouse_perms(self):
        """
        仓库：订单 view+change；ProductInstance view+change（stock 字段）；
        CompleteSet / Address / PrescriptionInfo / PrescriptionUpload view（配镜发货用）。
        字段级限制由 get_readonly_fields 实现，不在此处体现。
        """
        specs = [
            ('Order', 'view_orderinfo'),
            ('Order', 'change_orderinfo'),
            ('Order', 'view_completeset'),
            ('Order', 'view_orderlineitem'),
            ('Product', 'view_productinstance'),
            ('Product', 'change_productinstance'),
            ('Product', 'view_productinfo'),
            ('General', 'view_address'),
            ('Prescription', 'view_prescriptioninfo'),
            ('Prescription', 'view_prescriptionprism'),
            ('Prescription', 'view_prescriptionupload'),
        ]
        return self._perms(*specs)

    # ── 客服组权限 ────────────────────────────────────────────────────────────

    def _cs_perms(self):
        """
        客服：订单 view+change；客户 view+change；评价 view+change；
        优惠券 / 处方 / 地址 / CompleteSet / 支付 view；
        CustomerMessage / CustomerNotification view+add+change。
        """
        specs = [
            ('Order', 'view_orderinfo'),
            ('Order', 'change_orderinfo'),
            ('Order', 'view_completeset'),
            ('Order', 'view_orderpayment'),
            ('Customer', 'view_customerinfo'),
            ('Customer', 'change_customerinfo'),
            ('Customer', 'view_customermessage'),
            ('Customer', 'add_customermessage'),
            ('Customer', 'change_customermessage'),
            ('Customer', 'view_customernotification'),
            ('Customer', 'add_customernotification'),
            ('Customer', 'change_customernotification'),
            ('Product', 'view_productreview'),
            ('Product', 'change_productreview'),
            ('General', 'view_coupon'),
            ('General', 'view_couponredemption'),
            ('General', 'view_welcomecouponsettings'),
            ('General', 'view_address'),
            ('Prescription', 'view_prescriptioninfo'),
            ('Prescription', 'view_prescriptionprism'),
            ('Prescription', 'view_prescriptionupload'),
            ('Review', 'view_reviewinvite'),
        ]
        return self._perms(*specs)
