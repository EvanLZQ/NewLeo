"""Back-office behaviour of the coupon rules and the welcome-coupon settings:
roles, read-only vs editable fields, singleton, ledger, export."""
import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from General.models import Coupon, CouponRedemption, NewsletterSubscriber, WelcomeCouponSettings

User = get_user_model()

COUPON_BASE = {
    'code': 'ADM1', 'description': '', 'img_url': '', 'online': 'on',
    'frame_discount_type': 'Percentage', 'frame_discount_amount': '0',
    'lens_discount_type': 'Percentage', 'lens_discount_amount': '0',
    'shipping_discount_type': 'Percentage', 'shipping_discount_amount': '0',
    'order_discount_type': 'Percentage', 'order_discount_amount': '15',
    'redemptions-TOTAL_FORMS': '0', 'redemptions-INITIAL_FORMS': '0',
    'redemptions-MIN_NUM_FORMS': '0', 'redemptions-MAX_NUM_FORMS': '1000',
}


def _user(email, group_name=None, superuser=False):
    if superuser:
        u = User.objects.create_superuser(username=email, email=email, password='pw-12345-x')
    else:
        u = User.objects.create_user(username=email, email=email, password='pw-12345-x',
                                     is_staff=True)
        if group_name:
            u.groups.add(Group.objects.get(name=group_name))
    return User.objects.get(pk=u.pk)


class CouponPermissionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('setup_admin_groups', verbosity=0)

    def test_boss_group_gets_rules_perm_cs_does_not(self):
        boss = _user('boss@ex.com', '老板')
        cs = _user('cs@ex.com', '客服')
        wh = _user('wh@ex.com', '仓库')
        self.assertTrue(boss.has_perm('General.can_edit_coupon_rules'))
        self.assertFalse(cs.has_perm('General.can_edit_coupon_rules'))
        self.assertFalse(wh.has_perm('General.can_edit_coupon_rules'))
        self.assertTrue(boss.has_perm('General.change_welcomecouponsettings'))
        self.assertFalse(boss.has_perm('General.add_welcomecouponsettings'))
        self.assertFalse(boss.has_perm('General.delete_welcomecouponsettings'))
        self.assertTrue(cs.has_perm('General.view_welcomecouponsettings'))
        self.assertFalse(cs.has_perm('General.change_welcomecouponsettings'))
        self.assertTrue(cs.has_perm('General.view_couponredemption'))
        self.assertFalse(boss.has_perm('General.change_couponredemption'))
        self.assertFalse(boss.has_perm('Product.can_edit_prices'))   # unchanged

    def test_setup_is_idempotent_with_new_perms(self):
        call_command('setup_admin_groups', verbosity=0)
        call_command('setup_admin_groups', verbosity=0)
        self.assertEqual(Group.objects.get(name='老板').permissions.filter(
            codename='can_edit_coupon_rules').count(), 1)

    def _post_add(self, user, **over):
        self.client.force_login(user)
        data = dict(COUPON_BASE)
        data.update(over)
        return self.client.post(reverse('admin:General_coupon_add'), data)

    def test_boss_can_create_coupon_with_rules_and_discount(self):
        boss = _user('boss@ex.com', '老板')
        res = self._post_add(boss, min_order_amount='50.00', max_discount_amount='20',
                             usage_limit_total='100', usage_limit_per_customer='1',
                             valid_from='2027-01-01', expire_date='2027-02-01')
        self.assertEqual(res.status_code, 302, getattr(res, 'context', None) and res.context['adminform'].errors)
        c = Coupon.objects.get(code='ADM1')
        self.assertEqual(c.order_discount_amount, Decimal('15'))   # boss may set the discount
        self.assertEqual(c.min_order_amount, Decimal('50.00'))
        self.assertEqual(c.max_discount_amount, Decimal('20'))
        self.assertEqual((c.usage_limit_total, c.usage_limit_per_customer), (100, 1))
        self.assertEqual(c.valid_from, datetime.date(2027, 1, 1))

    def test_boss_without_rules_perm_cannot_set_rule_fields_or_discount(self):
        from django.contrib.auth.models import Permission
        # a boss-group account whose group lost the rules perm (rolled back after the test)
        Group.objects.get(name='老板').permissions.remove(
            Permission.objects.get(codename='can_edit_coupon_rules'))
        boss = _user('boss2@ex.com', '老板')
        self.assertFalse(boss.has_perm('General.can_edit_coupon_rules'))
        c = Coupon.objects.create(code='KEEP', online=True, usage_limit_total=5,
                                  order_discount_amount=Decimal('10'))
        self.client.force_login(boss)
        data = dict(COUPON_BASE, code='KEEP', usage_limit_total='999', min_order_amount='1',
                    order_discount_amount='99')
        self.client.post(reverse('admin:General_coupon_change', args=[c.pk]), data)
        c.refresh_from_db()
        self.assertEqual(c.usage_limit_total, 5)
        self.assertIsNone(c.min_order_amount)
        self.assertEqual(c.order_discount_amount, Decimal('10'))

    def test_view_only_staff_cannot_edit_or_add(self):
        cs = _user('cs@ex.com', '客服')
        c = Coupon.objects.create(code='VIEWONLY', online=True, usage_limit_total=5)
        self.client.force_login(cs)
        page = self.client.get(reverse('admin:General_coupon_change', args=[c.pk]))
        self.assertEqual(page.status_code, 200)
        res = self.client.post(reverse('admin:General_coupon_change', args=[c.pk]),
                               dict(COUPON_BASE, code='VIEWONLY', usage_limit_total='999'))
        self.assertEqual(res.status_code, 403)
        c.refresh_from_db()
        self.assertEqual(c.usage_limit_total, 5)
        self.assertEqual(self.client.get(reverse('admin:General_coupon_add')).status_code, 403)

    def test_warehouse_has_no_coupon_access(self):
        wh = _user('wh@ex.com', '仓库')
        self.client.force_login(wh)
        self.assertEqual(self.client.get(reverse('admin:General_coupon_changelist')).status_code, 403)

    def test_superuser_edits_everything(self):
        su = _user('su@ex.com', superuser=True)
        res = self._post_add(su, usage_limit_total='3')
        self.assertEqual(res.status_code, 302)
        self.assertEqual(Coupon.objects.get(code='ADM1').usage_limit_total, 3)


class CouponAdminPagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('setup_admin_groups', verbosity=0)

    def setUp(self):
        self.su = _user('su@ex.com', superuser=True)
        self.client.force_login(self.su)

    def test_changelist_filters_and_columns_render(self):
        c = Coupon.objects.create(code='L1', online=True, usage_limit_total=1)
        w = Coupon.objects.create(code='W1', online=True)
        NewsletterSubscriber.objects.create(email='w@ex.com', coupon=w)
        url = reverse('admin:General_coupon_changelist')
        self.assertEqual(self.client.get(url).status_code, 200)
        for v in ('welcome', 'limited', 'exhausted', 'unused'):
            res = self.client.get(url, {'usage': v})
            self.assertEqual(res.status_code, 200, v)
        res = self.client.get(url, {'usage': 'welcome'})
        self.assertContains(res, 'W1')
        self.assertNotContains(res, 'L1')
        self.assertEqual(self.client.get(url, {'q': 'w@ex.com'}).status_code, 200)

    def test_exhausted_filter_and_used_count(self):
        from General.coupon_testkit import CheckoutMixin, pay
        mixin = CheckoutMixin()
        c = Coupon.objects.create(code='EX1', online=True, usage_limit_total=1,
                                  order_discount_amount=Decimal('10'))
        user, client, address = mixin.make_user('ex@example.com')
        res = mixin.pending(user, client, address, 100, code='EX1')
        pay(mixin.order_of(res))
        url = reverse('admin:General_coupon_changelist')
        self.assertContains(self.client.get(url, {'usage': 'exhausted'}), 'EX1')
        page = self.client.get(reverse('admin:General_coupon_change', args=[c.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'ex@example.com')   # redemption inline (read-only)
        self.assertContains(page, 'name="redemptions-TOTAL_FORMS"')

    def test_redemption_admin_is_read_only_even_for_superuser(self):
        url = reverse('admin:General_couponredemption_add')
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(reverse('admin:General_couponredemption_changelist')).status_code, 200)

    def test_chinese_labels_present(self):
        from django.utils import translation
        with translation.override('zh-hans'):
            f = Coupon._meta.get_field('usage_limit_total')
            self.assertEqual(str(f.verbose_name), '总使用次数上限')
            self.assertIn('已付款', str(f.help_text))
            self.assertEqual(str(WelcomeCouponSettings._meta.verbose_name), '订阅欢迎优惠券设置')

    def test_export_includes_new_fields(self):
        Coupon.objects.create(code='XP1', online=True, usage_limit_total=7,
                              min_order_amount=Decimal('25'))
        url = reverse('admin:General_coupon_changelist')
        res = self.client.post(url, {
            'action': 'export_as_xlsx', '_selected_action': [Coupon.objects.get(code='XP1').pk]})
        self.assertEqual(res.status_code, 200)
        from io import BytesIO
        from openpyxl import load_workbook
        ws = load_workbook(BytesIO(res.content)).active
        header = [str(c.value) for c in ws[1]]
        self.assertIn('总使用次数上限', header)
        row = [c.value for c in ws[2]]
        self.assertIn('7', row)

    def test_import_old_spreadsheet_without_new_columns_uses_defaults(self):
        from io import BytesIO
        from openpyxl import Workbook
        from Leoptique.admin_import import import_xlsx
        wb = Workbook()
        ws = wb.active
        ws.append(['code', 'online', 'order_discount_amount'])
        ws.append(['IMP1', True, 12])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        created, updated, errors = import_xlsx(Coupon, buf)
        self.assertEqual((created, updated, errors), (1, 0, []))
        c = Coupon.objects.get(code='IMP1')
        self.assertIsNone(c.usage_limit_total)
        self.assertFalse(c.stackable_with_bogo)


class WelcomeSettingsAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('setup_admin_groups', verbosity=0)

    FORM = {
        'is_enabled': 'on', 'send_email': 'on', 'discount_percent': '40', 'scope': 'order',
        'max_discount_amount': '', 'validity_days': '14', 'min_order_amount': '30',
        'code_prefix': 'HI',
    }

    def test_boss_edits_settings(self):
        boss = _user('boss@ex.com', '老板')
        self.client.force_login(boss)
        url = reverse('admin:General_welcomecouponsettings_change', args=[1])
        self.assertEqual(self.client.get(url).status_code, 200)
        res = self.client.post(url, self.FORM)
        self.assertEqual(res.status_code, 302, res.context['adminform'].errors if res.context else '')
        cfg = WelcomeCouponSettings.objects.get(pk=1)
        self.assertEqual((cfg.discount_percent, cfg.validity_days, cfg.code_prefix),
                         (Decimal('40'), 14, 'HI'))
        self.assertFalse(cfg.stackable_with_bogo)

    def test_boss_form_rejects_bad_values(self):
        boss = _user('boss@ex.com', '老板')
        self.client.force_login(boss)
        url = reverse('admin:General_welcomecouponsettings_change', args=[1])
        res = self.client.post(url, dict(self.FORM, discount_percent='150', code_prefix='no way'))
        self.assertEqual(res.status_code, 200)   # re-rendered with errors
        self.assertEqual(WelcomeCouponSettings.objects.get(pk=1).discount_percent, Decimal('50'))

    def test_cs_can_view_but_not_change(self):
        cs = _user('cs@ex.com', '客服')
        self.client.force_login(cs)
        url = reverse('admin:General_welcomecouponsettings_change', args=[1])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url, self.FORM).status_code, 403)
        self.assertEqual(WelcomeCouponSettings.objects.get(pk=1).discount_percent, Decimal('50'))

    def test_warehouse_denied(self):
        self.client.force_login(_user('wh@ex.com', '仓库'))
        url = reverse('admin:General_welcomecouponsettings_change', args=[1])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_staff_with_change_perm_but_no_rules_perm_cannot_edit(self):
        from django.contrib.auth.models import Permission
        u = User.objects.create_user(username='p@ex.com', email='p@ex.com',
                                     password='pw-12345-x', is_staff=True)
        u.user_permissions.add(*Permission.objects.filter(
            codename__in=['view_welcomecouponsettings', 'change_welcomecouponsettings']))
        u = User.objects.get(pk=u.pk)
        self.client.force_login(u)
        url = reverse('admin:General_welcomecouponsettings_change', args=[1])
        self.assertEqual(self.client.post(url, self.FORM).status_code, 403)

    def test_singleton_no_add_no_delete_even_for_superuser(self):
        su = _user('su@ex.com', superuser=True)
        self.client.force_login(su)
        self.assertEqual(self.client.get(reverse('admin:General_welcomecouponsettings_add')).status_code, 403)
        res = self.client.post(reverse('admin:General_welcomecouponsettings_delete', args=[1]),
                               {'post': 'yes'})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(WelcomeCouponSettings.objects.count(), 1)

    def test_changelist_redirects_to_the_record(self):
        self.client.force_login(_user('boss@ex.com', '老板'))
        res = self.client.get(reverse('admin:General_welcomecouponsettings_changelist'))
        self.assertRedirects(
            res, reverse('admin:General_welcomecouponsettings_change', args=[1]),
            fetch_redirect_response=False)

    def test_subscriber_admin_shows_coupon_readonly(self):
        su = _user('su@ex.com', superuser=True)
        self.client.force_login(su)
        c = Coupon.objects.create(code='SUBC', online=True)
        s = NewsletterSubscriber.objects.create(email='s@ex.com', coupon=c)
        res = self.client.get(reverse('admin:General_newslettersubscriber_changelist'))
        self.assertContains(res, 'SUBC')
        res = self.client.get(reverse('admin:General_newslettersubscriber_change', args=[s.pk]))
        self.assertEqual(res.status_code, 200)
