"""Regression tests for audit batch 2 (backend, platform): P2-2, P2-6, P2-9,
P2-11, P3-2."""
import logging
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

import secrets as _secrets

# Throwaway credentials generated per run (no literal secrets in the repo).
TEST_PASSWORD = _secrets.token_urlsafe(16)

User = get_user_model()


class ThrottleSettingsTests(SimpleTestCase):
    def test_rates_are_defined_in_settings(self):
        rates = settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']
        for scope in ('register', 'subscribe', 'coupon_burst', 'coupon_day',
                      'guest_prescription', 'create_pending', 'completeset_create'):
            self.assertTrue(rates.get(scope), scope)

    def test_rates_can_be_overridden_or_switched_off_from_the_environment(self):
        from Leoptique import settings as s
        with mock.patch.dict('os.environ', {'THROTTLE_RATE_REGISTER': '3/min',
                                            'THROTTLE_RATE_SUBSCRIBE': 'off'}):
            self.assertEqual(s._rate('register', '10/hour'), '3/min')
            self.assertIsNone(s._rate('subscribe', '10/hour'))
            self.assertEqual(s._rate('create_pending', '60/hour'), '60/hour')

    def test_num_proxies_is_one(self):
        self.assertEqual(settings.REST_FRAMEWORK['NUM_PROXIES'], 1)


class OriginSettingsTests(SimpleTestCase):
    def test_no_wildcard_cors_regex(self):
        self.assertEqual(settings.CORS_ALLOWED_ORIGIN_REGEXES, [])

    def test_production_origins_are_https_only_and_explicit(self):
        # (the test run has DEBUG off, like production)
        expected = {'https://www.eyelovewear.com', 'https://eyelovewear.com',
                    'https://admin.eyelovewear.com'}
        self.assertEqual(set(settings.CORS_ALLOWED_ORIGINS), expected)
        self.assertEqual(set(settings.CSRF_TRUSTED_ORIGINS), expected)
        for origin in settings.CORS_ALLOWED_ORIGINS + settings.CSRF_TRUSTED_ORIGINS:
            self.assertTrue(origin.startswith('https://'), origin)
            self.assertNotIn('localhost', origin)

    def test_extra_origins_come_from_the_environment(self):
        import importlib
        from Leoptique import settings as s
        with mock.patch.dict('os.environ', {'CORS_EXTRA_ORIGINS': 'https://staging.example.com, ',
                                            'CSRF_EXTRA_ORIGINS': 'https://csrf.example.com'}):
            fresh = importlib.reload(s)
            try:
                self.assertIn('https://staging.example.com', fresh.CORS_ALLOWED_ORIGINS)
                self.assertIn('https://staging.example.com', fresh.CSRF_TRUSTED_ORIGINS)
                self.assertIn('https://csrf.example.com', fresh.CSRF_TRUSTED_ORIGINS)
                self.assertNotIn('https://csrf.example.com', fresh.CORS_ALLOWED_ORIGINS)
            finally:
                importlib.reload(s)

    def test_cookie_domain_is_unchanged(self):
        # www reads the csrftoken cookie that admin.* sets (document.cookie), so
        # the shared domain stays; see the batch 2 report (P2-6).
        self.assertEqual(settings.CSRF_COOKIE_DOMAIN, '.eyelovewear.com')
        self.assertEqual(settings.SESSION_COOKIE_DOMAIN, '.eyelovewear.com')


class CorsBehaviourTests(TestCase):
    def preflight(self, origin):
        return self.client.options('/api/products/filter', HTTP_ORIGIN=origin,
                                   HTTP_ACCESS_CONTROL_REQUEST_METHOD='GET',
                                   HTTP_X_FORWARDED_PROTO='https')

    def test_allowed_and_refused_origins(self):
        ok = self.preflight('https://www.eyelovewear.com')
        self.assertEqual(ok['Access-Control-Allow-Origin'], 'https://www.eyelovewear.com')
        self.assertEqual(ok['Access-Control-Allow-Credentials'], 'true')
        for bad in ('https://evil.eyelovewear.com', 'http://eyelovewear.com',
                    'https://localhost:5173', 'https://eyelovewear.com.evil.io'):
            self.assertNotIn('Access-Control-Allow-Origin', self.preflight(bad), bad)


class FrameOptionsTests(TestCase):
    def test_api_is_denied_and_admin_stays_same_origin(self):
        self.assertEqual(settings.X_FRAME_OPTIONS, 'DENY')
        api = self.client.get('/api/csrf/', HTTP_X_FORWARDED_PROTO='https')
        self.assertEqual(api['X-Frame-Options'], 'DENY')
        admin = self.client.get('/admin/login/', HTTP_X_FORWARDED_PROTO='https')
        self.assertEqual(admin['X-Frame-Options'], 'SAMEORIGIN')

    def test_deploy_check_has_no_frame_warning(self):
        from django.core.checks.security import base
        self.assertEqual(base.check_xframe_options_middleware(None), [])
        self.assertEqual(base.check_xframe_deny(None), [])


class ExceptionHandlerTests(TestCase):
    def test_unexpected_error_is_a_generic_json_500_and_logged(self):
        client = APIClient(raise_request_exception=False)
        with mock.patch('General.views.CurrencyConversion.objects') as objects, \
                self.assertLogs('elw.errors', level='ERROR') as logs:
            objects.all.side_effect = RuntimeError('db password is hunter2')
            res = client.get('/api/general/currency')
        self.assertEqual(res.status_code, 500)
        self.assertEqual(res.json()['error'].startswith('Something went wrong'), True)
        self.assertNotIn('hunter2', res.content.decode())
        self.assertIn('/api/general/currency', logs.output[0])
        self.assertIn('hunter2', '\n'.join(logs.output))     # the traceback IS logged

    def test_existing_4xx_shapes_are_untouched(self):
        res = APIClient().post('/api/user/login', {}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data, {'error': 'Invalid credentials'})
        res = APIClient().get('/api/user/summary')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(set(res.data), {'detail', 'code'})   # round 5: stable code added
        self.assertEqual(res.data['code'], 'not_authenticated')

    def test_throttled_response_shape(self):
        from rest_framework.exceptions import Throttled
        from Leoptique.exceptions import api_exception_handler
        res = api_exception_handler(Throttled(wait=5), {})
        self.assertEqual(res.status_code, 429)
        self.assertIn('detail', res.data)
        self.assertIn('error', res.data)


class LoggingTests(TestCase):
    def test_admin_alert_has_no_request_data_and_is_rate_limited(self):
        from Leoptique.logging_utils import MaxPerMinuteFilter, NoRequestAdminEmailHandler
        handler = NoRequestAdminEmailHandler(include_html=False)
        request = RequestFactory().post('/api/x', HTTP_COOKIE='sessionid=SECRETSESSION')
        with override_settings(ADMINS=[('a', 'ops@example.com')], DEBUG=False):
            try:
                raise ValueError('boom')
            except ValueError:
                import sys
                record = logging.LogRecord('django.request', logging.ERROR, __file__, 1,
                                           'Internal Server Error: /api/x', None, sys.exc_info())
            record.request = request
            handler.emit(record)
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body + mail.outbox[0].subject
        self.assertNotIn('SECRETSESSION', body)
        self.assertIn('ValueError', body)
        flood = MaxPerMinuteFilter(limit=2)
        verdicts = [flood.filter(None) for _ in range(4)]
        self.assertEqual(verdicts, [True, True, False, False])

    def test_logging_config_wires_django_and_app_errors_to_admins(self):
        self.assertIn('mail_admins', settings.LOGGING['loggers']['django']['handlers'])
        self.assertIn('mail_admins', settings.LOGGING['loggers']['elw.errors']['handlers'])
        self.assertNotIn('mail_admins', settings.LOGGING['root']['handlers'])


class AdminExportTests(TestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(username='root@example.com', password=TEST_PASSWORD)

    def _export(self, user, app, model, ids=None):
        from django.contrib.admin.sites import site
        from django.contrib.admin import ModelAdmin
        from Leoptique.admin_export import export_as_xlsx
        client = APIClient()
        client.force_login(user)
        client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        qs_model = __import__('django.apps', fromlist=['apps']).apps.get_model(app, model)
        pks = list(qs_model.objects.values_list('pk', flat=True)) if ids is None else ids
        return client.post('/admin/%s/%s/' % (app, model.lower()), {
            'action': 'export_as_xlsx', '_selected_action': pks, 'index': 0})

    def _cells(self, res):
        from openpyxl import load_workbook
        ws = load_workbook(BytesIO(res.content)).active
        return [[c.value for c in row] for row in ws.iter_rows()]

    def test_formula_cells_are_neutralised_but_numbers_are_not(self):
        from General.models import FAQ
        names = [f.name for f in FAQ._meta.fields if f.get_internal_type() in ('CharField', 'TextField')]
        FAQ.objects.create(**{n: '=HYPERLINK("http://evil","x")' for n in names})
        res = self._export(self.root, 'General', 'FAQ')
        self.assertEqual(res.status_code, 200)
        flat = [v for row in self._cells(res) for v in row if isinstance(v, str)]
        self.assertTrue(any(v.startswith("'=HYPERLINK") for v in flat), flat)
        self.assertFalse(any(v.startswith('=') for v in flat), flat)

    def test_safe_cell_rules(self):
        from Leoptique.admin_export import _safe_cell
        for danger in ('=1+1', '+SUM(A1)', '-2+3', '@cmd', '\tx', '\rx'):
            self.assertTrue(_safe_cell(danger).startswith("'"), danger)
        for fine in ('-5', '+3.50', '12', 'hello', '', 7, None):
            self.assertEqual(_safe_cell(fine), fine)

    def test_credential_models_cannot_be_exported_even_by_a_superuser(self):
        from oauth2_provider.models import AccessToken
        from django.contrib.admin.sites import site
        from django.core.exceptions import PermissionDenied
        from Leoptique.admin_export import export_as_xlsx
        request = RequestFactory().post('/')
        request.user = self.root
        for model in (AccessToken, __import__('django.contrib.sessions.models',
                                              fromlist=['Session']).Session):
            ma = site._registry.get(model)
            if ma is None:
                continue
            with self.assertRaises(PermissionDenied):
                export_as_xlsx(ma, request, model.objects.all())

    def _staff(self, *codenames):
        from django.contrib.auth.models import Permission
        staff = User.objects.create_user(username='s%d@example.com' % User.objects.count(),
                                         password=TEST_PASSWORD, is_staff=True)
        for c in codenames:
            staff.user_permissions.add(Permission.objects.get(codename=c))
        return User.objects.get(pk=staff.pk)

    def test_view_only_staff_can_export(self):
        from General.models import FAQ
        FAQ.objects.create()
        res = self._export(self._staff('view_faq'), 'General', 'FAQ')
        self.assertEqual(res.status_code, 200)
        self.assertIn('spreadsheetml', res['Content-Type'])
        self.assertGreaterEqual(len(self._cells(res)), 2)

    def test_staff_without_view_permission_cannot_export(self):
        from General.models import FAQ
        FAQ.objects.create()
        self.assertNotEqual(self._export(self._staff(), 'General', 'FAQ').status_code, 200)

    def test_superuser_export_unchanged(self):
        from General.models import FAQ
        FAQ.objects.create()
        self.assertEqual(self._export(self.root, 'General', 'FAQ').status_code, 200)

    def test_view_only_staff_cannot_export_credential_models(self):
        from django.core.exceptions import PermissionDenied
        from django.contrib.admin.sites import site
        from Leoptique.admin_export import export_as_xlsx
        from oauth2_provider.models import AccessToken
        request = RequestFactory().post('/')
        request.user = self._staff('view_accesstoken')
        ma = site._registry.get(AccessToken)
        if ma is not None:
            with self.assertRaises(PermissionDenied):
                export_as_xlsx(ma, request, AccessToken.objects.all())

    def test_view_only_staff_cannot_import(self):
        from django.urls import reverse
        staff = self._staff('view_faq')
        client = APIClient()
        client.force_login(staff)
        client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        url = reverse('admin:General_faq_import_xlsx')
        self.assertEqual(client.get(url).status_code, 403)
        from General.models import FAQ
        from openpyxl import Workbook
        wb = Workbook()
        wb.active.append(['Id'])
        buf = BytesIO()
        wb.save(buf)
        buf.name = 'x.xlsx'
        buf.seek(0)
        before = FAQ.objects.count()
        self.assertEqual(client.post(url, {'xlsx_file': buf}, format='multipart').status_code, 403)
        self.assertEqual(FAQ.objects.count(), before)
        # even with add+change permission, only superusers may import
        staff = self._staff('view_faq', 'add_faq', 'change_faq')
        client.force_login(staff)
        self.assertEqual(client.get(url).status_code, 403)
        page = client.get('/admin/General/faq/').content.decode()
        self.assertNotIn('from Excel', page)

    def test_token_like_columns_are_dropped(self):
        from Customer.models import CustomerInfo
        from Leoptique.admin_export import _is_sensitive_field
        self.assertTrue(_is_sensitive_field(CustomerInfo._meta.get_field('password')))
        from Leoptique.admin_export import _EXPORT_DENIED_MODELS
        self.assertIn('customer.passwordresetcode', _EXPORT_DENIED_MODELS)
