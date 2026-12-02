"""
权限分组测试：
  - setup_admin_groups 幂等性
  - 各组模型权限
  - 只读字段（通过 Admin change 页面验证）
  - 防提权（老板不能改 is_superuser / is_staff / groups）
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from Product.models import ProductInfo, ProductInstance

User = get_user_model()


def _product(model_number='ADM-001', price='100.00'):
    from decimal import Decimal
    return ProductInfo.objects.create(
        model_number=model_number, price=Decimal(price),
        letter_size='M', string_size='52-18-145', frame_weight=20,
        frame_width=140, lens_width=52, bridge=18, temple_length=145,
        lens_height=40, upper_wearable_width=130, lower_wearable_width=125,
        nose_pad='Standard', frame_style='Full-Rim',
    )


def _sku(product, sku='ADM-SKU-001', price='100.00'):
    from decimal import Decimal
    return ProductInstance.objects.create(
        product=product, sku=sku, price=Decimal(price),
        color_base_name='black', color_display_name='Black',
    )


class SetupAdminGroupsTests(TestCase):
    def test_groups_created(self):
        call_command('setup_admin_groups', verbosity=0)
        self.assertTrue(Group.objects.filter(name='老板').exists())
        self.assertTrue(Group.objects.filter(name='仓库').exists())
        self.assertTrue(Group.objects.filter(name='客服').exists())

    def test_idempotent(self):
        call_command('setup_admin_groups', verbosity=0)
        call_command('setup_admin_groups', verbosity=0)
        self.assertEqual(Group.objects.filter(name='老板').count(), 1)
        self.assertEqual(Group.objects.filter(name='仓库').count(), 1)
        self.assertEqual(Group.objects.filter(name='客服').count(), 1)

    def test_can_edit_prices_perm_exists(self):
        from django.contrib.auth.models import Permission
        call_command('setup_admin_groups', verbosity=0)
        self.assertTrue(
            Permission.objects.filter(codename='can_edit_prices').exists()
        )

    def test_price_perm_not_in_boss_group(self):
        call_command('setup_admin_groups', verbosity=0)
        boss = Group.objects.get(name='老板')
        self.assertFalse(
            boss.permissions.filter(codename='can_edit_prices').exists()
        )

    def test_idempotent_permissions_equal(self):
        call_command('setup_admin_groups', verbosity=0)
        boss = Group.objects.get(name='老板')
        first_perms = set(boss.permissions.values_list('codename', flat=True))
        call_command('setup_admin_groups', verbosity=0)
        boss.refresh_from_db()
        second_perms = set(boss.permissions.values_list('codename', flat=True))
        self.assertEqual(first_perms, second_perms)


class GroupModelPermTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('setup_admin_groups', verbosity=0)
        cls.boss_group = Group.objects.get(name='老板')
        cls.warehouse_group = Group.objects.get(name='仓库')
        cls.cs_group = Group.objects.get(name='客服')

    def _make_user(self, email, group):
        u = User.objects.create_user(username=email, password='pass123', is_staff=True)
        u.refresh_from_db()
        u.groups.add(group)
        # Return a fresh instance so there is no stale permission cache.
        return User.objects.get(pk=u.pk)

    def test_boss_cannot_edit_prices(self):
        boss = self._make_user('boss@ex.com', self.boss_group)
        self.assertFalse(boss.has_perm('Product.can_edit_prices'))

    def test_boss_can_change_productinfo(self):
        boss = self._make_user('boss2@ex.com', self.boss_group)
        self.assertTrue(boss.has_perm('Product.change_productinfo'))

    def test_boss_cannot_delete_productinfo(self):
        boss = self._make_user('boss3@ex.com', self.boss_group)
        self.assertFalse(boss.has_perm('Product.delete_productinfo'))

    def test_warehouse_can_change_orderinfo(self):
        wh = self._make_user('wh@ex.com', self.warehouse_group)
        self.assertTrue(wh.has_perm('Order.change_orderinfo'))

    def test_warehouse_cannot_view_customer(self):
        wh = self._make_user('wh2@ex.com', self.warehouse_group)
        self.assertFalse(wh.has_perm('Customer.view_customerinfo'))

    def test_cs_can_change_productreview(self):
        cs = self._make_user('cs@ex.com', self.cs_group)
        self.assertTrue(cs.has_perm('Product.change_productreview'))

    def test_cs_cannot_delete_orderinfo(self):
        cs = self._make_user('cs2@ex.com', self.cs_group)
        self.assertFalse(cs.has_perm('Order.delete_orderinfo'))


class ReadonlyFieldsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('setup_admin_groups', verbosity=0)
        cls.boss_group = Group.objects.get(name='老板')
        cls.product = _product('RO-001')
        cls.sku = _sku(cls.product, 'RO-SKU-001')

    def _boss_user(self):
        u = User.objects.create_user(
            username='boss_ro@ex.com', password='pass123', is_staff=True)
        u.refresh_from_db()
        u.groups.add(self.boss_group)
        return User.objects.get(pk=u.pk)

    def _superuser(self):
        u = User.objects.create_superuser(
            username='su_ro@ex.com', password='pass123')
        u.refresh_from_db()
        return u

    def test_boss_price_field_is_readonly_on_productinfo(self):
        boss = self._boss_user()
        self.client.force_login(boss)
        url = reverse('admin:Product_productinfo_change', args=[self.product.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        # price field should appear as readonly text, not as an input
        self.assertNotIn('name="price"', content)

    def test_superuser_price_field_is_editable_on_productinfo(self):
        su = self._superuser()
        self.client.force_login(su)
        url = reverse('admin:Product_productinfo_change', args=[self.product.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        # price should be an editable input for superuser
        self.assertIn('name="price"', content)


class AntiPrivilegeEscalationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('setup_admin_groups', verbosity=0)
        cls.boss_group = Group.objects.get(name='老板')

    def _boss_user(self, email='boss_pe@ex.com'):
        u = User.objects.create_user(
            username=email, password='pass123', is_staff=True)
        u.refresh_from_db()
        u.groups.add(self.boss_group)
        # Fresh instance to avoid stale permission cache.
        return User.objects.get(pk=u.pk)

    def _superuser(self):
        u = User.objects.create_superuser(
            username='su_pe@ex.com', password='pass123')
        u.refresh_from_db()
        return u

    def test_boss_cannot_view_superuser_change_page(self):
        su = self._superuser()
        boss = self._boss_user()
        self.client.force_login(boss)
        url = reverse('admin:Customer_customerinfo_change', args=[su.pk])
        resp = self.client.get(url)
        # has_change_permission returns False for superuser objects → 403
        self.assertEqual(resp.status_code, 403)

    def test_boss_cannot_set_is_superuser(self):
        boss = self._boss_user()
        target = User.objects.create_user(
            username='target@ex.com', password='pass123', is_staff=True)
        target.refresh_from_db()
        self.client.force_login(boss)
        url = reverse('admin:Customer_customerinfo_change', args=[target.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        # is_superuser should NOT appear as an editable checkbox
        # (it's in readonly_fields for non-superusers)
        self.assertNotIn('name="is_superuser"', content)

    def test_boss_cannot_set_groups_on_self(self):
        boss = self._boss_user('boss_self@ex.com')
        self.client.force_login(boss)
        url = reverse('admin:Customer_customerinfo_change', args=[boss.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        # groups should NOT appear as an editable field
        self.assertNotIn('name="groups"', content)
