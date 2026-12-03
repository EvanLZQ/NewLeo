"""
Tests for the admin i18n layer (PR-2).

Run:
    /tmp/elw-be-venv/bin/python manage.py test Leoptique
"""

from django.test import TestCase, RequestFactory, override_settings, Client
from django.contrib import admin
from django.utils import translation
from django.utils.translation import get_language


# ─────────────────────────────────────────────────────────────────────────────
# T1: bilingual helper returns zh when language is zh, en otherwise
# ─────────────────────────────────────────────────────────────────────────────

class BilingualTest(TestCase):
    def test_returns_zh_in_zh_context(self):
        from Leoptique.apps import _make_bilingual
        s = _make_bilingual('中文', 'English')
        with translation.override('zh-hans'):
            self.assertEqual(str(s), '中文')

    def test_returns_en_in_en_context(self):
        from Leoptique.apps import _make_bilingual
        s = _make_bilingual('中文', 'English')
        with translation.override('en'):
            self.assertEqual(str(s), 'English')

    def test_returns_en_when_no_language(self):
        from Leoptique.apps import _make_bilingual
        s = _make_bilingual('中文', 'English')
        with translation.override(None):
            self.assertEqual(str(s), 'English')

    def test_zh_hant_matches_zh_prefix(self):
        from Leoptique.apps import _make_bilingual
        s = _make_bilingual('繁體', 'Traditional')
        with translation.override('zh-hant'):
            self.assertEqual(str(s), '繁體')


# ─────────────────────────────────────────────────────────────────────────────
# T2: dict key validity — every key resolves to a real model/field/choice
# ─────────────────────────────────────────────────────────────────────────────

class DictKeyValidityTest(TestCase):
    """Verifies that every key in admin_zh.py resolves to a real object."""

    def test_models_keys_resolve(self):
        from django.apps import apps as django_apps
        from Leoptique import admin_zh
        for model_key in admin_zh.MODELS:
            app_label, model_name = model_key.split('.')
            with self.subTest(model_key=model_key):
                try:
                    django_apps.get_model(app_label, model_name)
                except LookupError as e:
                    self.fail(f"MODELS key {model_key!r} cannot resolve: {e}")

    def test_fields_keys_resolve(self):
        from django.apps import apps as django_apps
        from Leoptique import admin_zh
        from Leoptique.apps import _split_field_key
        for field_key in admin_zh.FIELDS:
            with self.subTest(field_key=field_key):
                try:
                    app_label, model_name, field_name = _split_field_key(field_key)
                    model = django_apps.get_model(app_label, model_name)
                    model._meta.get_field(field_name)
                except Exception as e:
                    self.fail(f"FIELDS key {field_key!r} cannot resolve: {e}")

    def test_help_keys_resolve(self):
        from django.apps import apps as django_apps
        from Leoptique import admin_zh
        from Leoptique.apps import _split_field_key
        for field_key in admin_zh.HELP:
            with self.subTest(field_key=field_key):
                try:
                    app_label, model_name, field_name = _split_field_key(field_key)
                    model = django_apps.get_model(app_label, model_name)
                    model._meta.get_field(field_name)
                except Exception as e:
                    self.fail(f"HELP key {field_key!r} cannot resolve: {e}")

    def test_choices_keys_resolve_and_values_match(self):
        from django.apps import apps as django_apps
        from Leoptique import admin_zh
        from Leoptique.apps import _split_field_key
        for field_key, choices_map in admin_zh.CHOICES.items():
            with self.subTest(field_key=field_key):
                try:
                    app_label, model_name, field_name = _split_field_key(field_key)
                    model = django_apps.get_model(app_label, model_name)
                    field = model._meta.get_field(field_name)
                    if not getattr(field, 'choices', None):
                        self.fail(f"CHOICES key {field_key!r}: field has no choices")
                    real_values = {str(v) for v, _ in field.choices}
                    for dict_val in choices_map:
                        self.assertIn(
                            str(dict_val), real_values,
                            msg=f"CHOICES key {field_key!r}: value {dict_val!r} not in field.choices"
                        )
                except Exception as e:
                    self.fail(f"CHOICES key {field_key!r} cannot resolve: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# T3: OAuth models → non-superuser gets 403
# ─────────────────────────────────────────────────────────────────────────────

class OAuthSuperuserOnlyTest(TestCase):
    def setUp(self):
        from Customer.models import CustomerInfo
        self.superuser = CustomerInfo.objects.create_superuser(
            username='su_test_i18n', email='su_test_i18n@test.com', password='pass')
        self.staff = CustomerInfo.objects.create_user(
            username='staff_test_i18n', email='staff_test_i18n@test.com', password='pass',
            is_staff=True)

    def tearDown(self):
        from Customer.models import CustomerInfo
        CustomerInfo.objects.filter(
            username__in=['su_test_i18n', 'staff_test_i18n']).delete()

    def _get_oauth_model(self):
        """Return first OAuth model registered."""
        OAUTH_APPS = {'oauth2_provider', 'social_django', 'drf_social_oauth2'}
        for model, _ in admin.site._registry.items():
            if model._meta.app_label in OAUTH_APPS:
                return model
        return None

    def test_superuser_has_module_permission(self):
        model = self._get_oauth_model()
        if model is None:
            self.skipTest("No OAuth models registered")
        factory = RequestFactory()
        req = factory.get('/')
        req.user = self.superuser
        model_admin = admin.site._registry[model]
        self.assertTrue(model_admin.has_module_permission(req))

    def test_staff_no_module_permission(self):
        model = self._get_oauth_model()
        if model is None:
            self.skipTest("No OAuth models registered")
        factory = RequestFactory()
        req = factory.get('/')
        req.user = self.staff
        model_admin = admin.site._registry[model]
        self.assertFalse(model_admin.has_module_permission(req))

    def test_staff_no_view_permission(self):
        model = self._get_oauth_model()
        if model is None:
            self.skipTest("No OAuth models registered")
        factory = RequestFactory()
        req = factory.get('/')
        req.user = self.staff
        model_admin = admin.site._registry[model]
        self.assertFalse(model_admin.has_view_permission(req))


# ─────────────────────────────────────────────────────────────────────────────
# T4: Email language lock
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class EmailLanguageLockTest(TestCase):
    def test_welcome_email_is_english_in_zh_context(self):
        from Customer.models import CustomerInfo
        from Customer.email_service import send_welcome_email
        import django.core.mail

        user = CustomerInfo.objects.create_user(
            username='emailtest_i18n', email='emailtest_i18n@test.com',
            password='pass', first_name='Alice')
        try:
            with translation.override('zh-hans'):
                send_welcome_email(user)
            self.assertEqual(len(django.core.mail.outbox), 1)
            subject = django.core.mail.outbox[0].subject
            self.assertNotRegex(subject, r'[一-鿿]',
                                msg="Welcome email subject should not contain Chinese characters")
        finally:
            user.delete()
            django.core.mail.outbox.clear()

    def test_password_reset_email_is_english_in_zh_context(self):
        from Customer.email_service import send_password_reset_code
        import django.core.mail

        with translation.override('zh-hans'):
            send_password_reset_code('test_reset@test.com', '123456', 'Bob')

        self.assertEqual(len(django.core.mail.outbox), 1)
        subject = django.core.mail.outbox[0].subject
        self.assertNotRegex(subject, r'[一-鿿]',
                            msg="Password reset email subject should not contain Chinese characters")
        django.core.mail.outbox.clear()


# ─────────────────────────────────────────────────────────────────────────────
# T5: Hidden models are not in admin registry
# ─────────────────────────────────────────────────────────────────────────────

class HiddenModelsTest(TestCase):
    def test_lens_v1_models_not_registered(self):
        from Lens.models import LensUsage, LensColor, LensDensity, LensCoating, LensIndex
        for model in [LensUsage, LensColor, LensDensity, LensCoating, LensIndex]:
            with self.subTest(model=model.__name__):
                self.assertNotIn(model, admin.site._registry,
                                 msg=f"{model.__name__} should be unregistered from admin")

    def test_shoppingcart_wishlist_not_registered(self):
        from Customer.models import ShoppingCart, WishList
        for model in [ShoppingCart, WishList]:
            with self.subTest(model=model.__name__):
                self.assertNotIn(model, admin.site._registry,
                                 msg=f"{model.__name__} should be unregistered from admin")


# ─────────────────────────────────────────────────────────────────────────────
# T6: Admin locale middleware switches language for /admin/ only
# ─────────────────────────────────────────────────────────────────────────────

class AdminLocaleMiddlewareTest(TestCase):
    def _run_middleware(self, path):
        from Leoptique.admin_locale import AdminLocaleMiddleware
        captured = []

        def get_response(request):
            captured.append(get_language())
            from django.http import HttpResponse
            return HttpResponse('ok')

        factory = RequestFactory()
        request = factory.get(path)
        middleware = AdminLocaleMiddleware(get_response)
        middleware(request)
        return captured[0]

    def test_admin_path_uses_zh_hans(self):
        lang = self._run_middleware('/admin/')
        self.assertEqual(lang, 'zh-hans')

    def test_api_path_unchanged(self):
        with translation.override('en-us'):
            lang = self._run_middleware('/api/products/')
        self.assertEqual(lang, 'en-us')


# ─────────────────────────────────────────────────────────────────────────────
# T7: Admin page Chinese label fixes (PR-16 fix verification)
# ─────────────────────────────────────────────────────────────────────────────

class AdminZhFixesTest(TestCase):
    """Verify that admin pages render Chinese labels after the PR-16 fixes.

    Uses the Django test client logged in as a superuser to request admin
    change/changelist pages and asserts that known-fixed English strings are
    absent and their Chinese replacements are present.
    """

    @classmethod
    def setUpTestData(cls):
        from Customer.models import CustomerInfo
        cls.su = CustomerInfo.objects.create_superuser(
            username='zh_fix_su@test.com',
            email='zh_fix_su@test.com',
            password='testpass123',
        )
        # Minimal Product data so we can open change pages
        from Product.models import ProductInfo, ProductInstance
        cls.product = ProductInfo.objects.create(
            model_number='ZHTEST01',
            name='ZH Test Frame',
            price='99.00',
            frame_weight=20,
            frame_width=136,
            lens_width=48,
            bridge=20,
            temple_length=142,
            lens_height=40,
            upper_wearable_width=140,
            lower_wearable_width=130,
        )
        cls.sku = ProductInstance.objects.create(
            product=cls.product,
            sku='ZHTEST01-BLK',
            color_display_name='Black',
            color_base_name='black',
            price='99.00',
        )
        # Minimal Order data
        from General.models import Address
        from Order.models import OrderInfo
        cls.address = Address.objects.create(
            full_name='Test User',
            phone='1234567890',
            address='123 Main St',
            city='Toronto',
            province_state='ON',
            country='Canada',
            post_code='M1M1M1',
        )
        cls.order = OrderInfo.objects.create(
            email='testorder@test.com',
            order_number='TEST-ORD-001',
            refound_amount='0.00',
            store_credit_used='0.00',
            store_credit_gained='0.00',
            shipping_cost='0.00',
            customs_fee='0.00',
            accessory_total='0.00',
            sub_total='0.00',
            total_amount='0.00',
        )

    @classmethod
    def tearDownClass(cls):
        from Customer.models import CustomerInfo
        CustomerInfo.objects.filter(username='zh_fix_su@test.com').delete()
        super().tearDownClass()

    def _client(self):
        c = Client()
        c.force_login(self.su)
        return c

    def _get_admin(self, path):
        """GET an admin page and return the response (forced zh-hans via middleware)."""
        return self._client().get(path)

    # ── Issue 1: ProductInstance slug label ──────────────────────────────────

    def test_sku_change_slug_label_is_chinese(self):
        url = f'/admin/Product/productinstance/{self.sku.pk}/change/'
        resp = self._get_admin(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn('URL 别名', content, 'slug field label should be "URL 别名"')
        # The old English label should not appear as a form label
        # (note: "Slug" may appear in JS/breadcrumbs but should not be a field label)
        self.assertNotIn('>Slug<', content, 'raw "Slug" label should not appear')

    # ── Issue 2: ProductInfo Highlights / String size labels ─────────────────

    def test_product_change_highlights_label_is_chinese(self):
        url = f'/admin/Product/productinfo/{self.product.pk}/change/'
        resp = self._get_admin(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn('卖点亮点', content, '"卖点亮点" label should appear')
        self.assertNotIn('>Highlights<', content, 'English "Highlights" label should be gone')

    def test_product_change_string_size_label_is_chinese(self):
        url = f'/admin/Product/productinfo/{self.product.pk}/change/'
        resp = self._get_admin(url)
        content = resp.content.decode()
        self.assertIn('数值尺码', content, '"数值尺码" label should appear')
        self.assertNotIn('>String size<', content, 'English "String size" label should be gone')

    def test_product_change_highlights_help_is_chinese(self):
        url = f'/admin/Product/productinfo/{self.product.pk}/change/'
        resp = self._get_admin(url)
        content = resp.content.decode()
        self.assertNotIn('Optional, up to', content, 'English help text should be gone')
        self.assertIn('留空则隐藏卖点卡片', content, 'Chinese help text should appear')

    # ── Issue 3: "Product Tags" inline label ─────────────────────────────────

    def test_product_change_product_tags_inline_is_chinese(self):
        url = f'/admin/Product/productinfo/{self.product.pk}/change/'
        resp = self._get_admin(url)
        content = resp.content.decode()
        self.assertIn('产品标签', content, '"产品标签" inline header should appear')
        self.assertNotIn('Product Tags', content, 'English "Product Tags" should be gone')

    # ── Issue 5: Order comment / payment_type labels ──────────────────────────

    def test_order_change_comment_label_is_chinese(self):
        url = f'/admin/Order/orderinfo/{self.order.pk}/change/'
        resp = self._get_admin(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn('备注', content, '"备注" label should appear for comment field')
        self.assertNotIn('>Comment<', content, 'English "Comment" label should be gone')

    def test_order_change_payment_type_label_is_chinese(self):
        url = f'/admin/Order/orderinfo/{self.order.pk}/change/'
        resp = self._get_admin(url)
        content = resp.content.decode()
        self.assertIn('支付方式', content, '"支付方式" label should appear')
        self.assertNotIn('>Payment type<', content, 'English "Payment type" should be gone')

    # ── Issue 5: __str__ for Address, WishList, ShoppingCart ─────────────────

    def test_address_str(self):
        from General.models import Address
        addr = Address(full_name='Alice Wong', address='100 Queen St', city='Ottawa',
                       province_state='ON', country='Canada', post_code='K1A0A6')
        self.assertEqual(str(addr), 'Alice Wong, 100 Queen St, Ottawa')

    def test_wishlist_str(self):
        from Customer.models import WishList
        wl = WishList.objects.create()
        self.assertIn('WishList #', str(wl))
        wl.delete()

    def test_shoppingcart_str(self):
        from Customer.models import ShoppingCart
        sc = ShoppingCart.objects.create()
        self.assertIn('ShoppingCart #', str(sc))
        sc.delete()

    def test_wishlist_str_with_customer(self):
        from Customer.models import CustomerInfo
        # CustomerInfo.save() auto-creates WishList and ShoppingCart
        user = CustomerInfo.objects.create_user(
            username='wl_test_str@test.com', password='pass')
        try:
            wl = user.wish_list
            self.assertIn('WishList #', str(wl))
            self.assertIn('wl_test_str@test.com', str(wl))
        finally:
            user.delete()

    def test_shoppingcart_str_with_customer(self):
        from Customer.models import CustomerInfo
        user = CustomerInfo.objects.create_user(
            username='sc_test_str@test.com', password='pass')
        try:
            sc = user.shopping_cart
            self.assertIn('ShoppingCart #', str(sc))
            self.assertIn('sc_test_str@test.com', str(sc))
        finally:
            user.delete()

    # ── Issue 6: Export action description ───────────────────────────────────

    def test_export_action_description_is_chinese(self):
        url = '/admin/Product/productinfo/'
        resp = self._get_admin(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn('导出所选项为 Excel', content)
        self.assertNotIn('Export selected to Excel', content)

    # ── API isolation: __str__ changes do not affect serializer output ────────

    def test_address_api_serializer_unaffected(self):
        """AddressSerializer uses explicit fields, not __str__."""
        from General.serializer import AddressSerializer
        addr = self.address
        data = AddressSerializer(addr).data
        self.assertEqual(data['full_name'], 'Test User')
        self.assertEqual(data['city'], 'Toronto')
        # __str__ representation should NOT appear as a serializer field
        combined_str = str(addr)
        self.assertNotIn(combined_str, str(data))


# ─────────────────────────────────────────────────────────────────────────────
# T8: Jazzmin "General" tab translation (locale .mo)
# ─────────────────────────────────────────────────────────────────────────────

class JazzminGeneralTabTranslationTest(TestCase):
    """Verify that the project locale .mo translates 'General' to '常规' in zh-hans."""

    def test_general_translates_to_zh(self):
        from django.utils.translation import gettext as _
        with translation.override('zh-hans'):
            result = _('General')
        self.assertEqual(result, '常规',
                         "Django should translate 'General' → '常规' via project locale .mo")

    def test_general_stays_english_in_en(self):
        from django.utils.translation import gettext as _
        with translation.override('en'):
            result = _('General')
        self.assertEqual(result, 'General')
