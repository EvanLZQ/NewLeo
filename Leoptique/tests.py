"""
Tests for the admin i18n layer (PR-2).

Run:
    /tmp/elw-be-venv/bin/python manage.py test Leoptique
"""

from django.test import TestCase, RequestFactory, override_settings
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
