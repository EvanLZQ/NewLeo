"""Regression tests for audit batch 2 (backend, accounts): P2-2, P2-3, P2-5,
P2-8, P2-9, P2-13."""
import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, RefreshToken
from rest_framework.test import APIClient

import secrets as _secrets

# Throwaway credentials generated per run (no literal secrets in the repo).
TEST_PASSWORD = _secrets.token_urlsafe(16)
NEW_TEST_PASSWORD = _secrets.token_urlsafe(16)

User = get_user_model()
GOOGLE = '/api/user/googlelogin'


def _client():
    c = APIClient()
    c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
    return c


def _google_info(email, verified=True, **extra):
    info = {'iss': 'accounts.google.com', 'email': email, 'email_verified': verified,
            'given_name': 'Gina', 'family_name': 'Goog', 'picture': 'http://x/p.png'}
    info.update(extra)
    return info


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def google(self, client, email, **kw):
        with mock.patch('Customer.views.id_token.verify_oauth2_token',
                        return_value=_google_info(email, **kw)), \
                self.settings(GOOGLE_OAUTH_CLIENT_ID='cid'):
            return client.post(GOOGLE, {'credential': 'tok'}, format='json')


def _make_token(user):
    app = Application.objects.create(
        name='t', client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_PASSWORD)
    at = AccessToken.objects.create(user=user, token='tok-' + user.username, application=app,
                                    expires=timezone.now() + datetime.timedelta(days=1), scope='read')
    RefreshToken.objects.create(user=user, token='ref-' + user.username, access_token=at,
                                application=app)
    return at


class GoogleLoginCaseTests(_Base):
    def test_mixed_case_google_email_reuses_the_existing_account(self):
        existing = User.objects.create_user(username='jane@example.com', password=TEST_PASSWORD)
        res = self.google(_client(), 'Jane@Example.com')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(User.objects.filter(username__iexact='jane@example.com').count(), 1)
        self.assertEqual(self.client_session_user(res), existing.pk)

    def client_session_user(self, res):
        from django.contrib.sessions.models import Session
        sid = res.client.cookies['sessionid'].value if hasattr(res, 'client') else None
        return int(Session.objects.get(session_key=sid).get_decoded()['_auth_user_id'])

    def test_legacy_mixed_case_username_is_found_too(self):
        legacy = User.objects.create_user(username='Mixed@Example.com', password=TEST_PASSWORD)
        self.google(_client(), 'mixed@example.com')
        self.assertEqual(User.objects.filter(username__iexact='mixed@example.com').count(), 1)
        legacy.refresh_from_db()
        self.assertEqual(legacy.first_name, 'Gina')

    def test_new_google_user_is_created_lowercased_with_email_and_welcome_mail(self):
        from django.core import mail
        res = self.google(_client(), 'New.Person@Example.com')
        self.assertEqual(res.status_code, 200)
        user = User.objects.get(username='new.person@example.com')
        self.assertEqual(user.email, 'new.person@example.com')
        self.assertEqual(len(mail.outbox), 1)

    def test_two_google_logins_never_duplicate(self):
        for _ in range(2):
            self.google(_client(), 'dup@example.com')
        self.assertEqual(User.objects.filter(username__iexact='dup@example.com').count(), 1)

    def test_unverified_email_is_still_refused(self):
        self.assertEqual(self.google(_client(), 'x@example.com', verified=False).status_code, 400)

    def test_no_oauth_token_or_cookie_is_issued_any_more(self):
        res = self.google(_client(), 'nt@example.com')
        self.assertNotIn('access_token', res.cookies)
        self.assertNotIn('refresh_token', res.cookies)
        self.assertEqual(AccessToken.objects.count(), 0)


class TokenLifecycleTests(_Base):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='t@example.com', password=TEST_PASSWORD)
        self.at = _make_token(self.user)

    def test_logout_revokes_tokens(self):
        c = _client()
        c.force_login(self.user)
        self.assertEqual(c.post('/api/user/logout').status_code, 200)
        self.assertFalse(AccessToken.objects.filter(user=self.user).exists())
        self.assertFalse(RefreshToken.objects.filter(user=self.user).exists())

    def test_logout_without_login_is_fine(self):
        self.assertEqual(_client().post('/api/user/logout').status_code, 200)
        self.assertTrue(AccessToken.objects.filter(user=self.user).exists())  # not someone else's

    def test_password_reset_revokes_tokens(self):
        from Customer.models import PasswordResetCode
        rc = PasswordResetCode(email=self.user.username)
        rc.set_code('123456')
        rc.save()
        res = _client().post('/api/user/forgot-password/reset', {
            'email': self.user.username, 'code': '123456',
            'new_password': NEW_TEST_PASSWORD, 'confirm_password': NEW_TEST_PASSWORD},
            format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(AccessToken.objects.filter(user=self.user).exists())

    def test_token_cookie_no_longer_authenticates_anything(self):
        c = _client()
        c.cookies['access_token'] = self.at.token
        self.assertEqual(c.get('/api/user/profile_brief').status_code, 403)
        self.assertEqual(c.get('/api/user/summary').status_code, 403)
        self.assertEqual(c.get('/api/user/get_prescription').status_code, 403)

    def test_token_cookie_cannot_drive_a_state_change_without_csrf(self):
        c = _client()
        c.cookies['access_token'] = self.at.token
        res = c.post('/api/order/createcompleteset', {'frame': {'sku': 'NOPE'}}, format='json')
        # anonymous (cookie ignored), so the pair is not tied to the token's user
        self.assertNotEqual(res.status_code, 201)

    def test_session_login_still_works_for_profile_and_avatar_views(self):
        c = _client()
        c.force_login(self.user)
        self.assertEqual(c.get('/api/user/profile_brief').status_code, 200)
        self.assertEqual(c.get('/api/user/summary').status_code, 200)

    def test_default_authentication_classes_exclude_the_token_cookie(self):
        from django.conf import settings
        self.assertNotIn('Leoptique.authentication.AccessTokenAuthentication',
                         settings.REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES'])


class DeadRouteTests(_Base):
    def test_update_prescription_route_is_gone(self):
        with self.assertRaises(NoReverseMatch):
            reverse('update_prescription')
        user = User.objects.create_user(username='r@example.com', password=TEST_PASSWORD)
        c = _client()
        c.force_login(user)
        self.assertEqual(c.patch('/api/user/update_prescription', {}, format='json').status_code, 404)


class BlacklistLoginTests(_Base):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='bad@example.com', password=TEST_PASSWORD)
        User.objects.filter(pk=self.user.pk).update(in_blacklist=True)

    def test_password_login_is_refused_with_a_clear_message(self):
        res = _client().post('/api/user/login', {'username': 'BAD@example.com',
                                                 'password': TEST_PASSWORD}, format='json')
        self.assertEqual((res.status_code, res.data['code']), (403, 'account_blocked'))
        self.assertIn('contact support', res.data['error'])
        self.assertNotIn('sessionid', res.cookies)

    def test_wrong_password_is_still_the_plain_invalid_credentials(self):
        res = _client().post('/api/user/login', {'username': 'bad@example.com',
                                                 'password': 'nope'}, format='json')
        self.assertEqual((res.status_code, res.data['error']), (400, 'Invalid credentials'))

    def test_google_login_is_refused(self):
        res = self.google(_client(), 'bad@example.com')
        self.assertEqual((res.status_code, res.data['code']), (403, 'account_blocked'))

    def test_normal_users_log_in_as_before(self):
        User.objects.create_user(username='ok@example.com', password=TEST_PASSWORD)
        res = _client().post('/api/user/login', {'username': 'ok@example.com',
                                                 'password': TEST_PASSWORD}, format='json')
        self.assertEqual(res.status_code, 200)


class RegisterThrottleAndInputTests(_Base):
    def test_register_is_throttled_per_ip(self):
        c = _client()
        codes = [c.post('/api/user/create_user', {'username': 'bad'}, format='json').status_code
                 for _ in range(11)]
        self.assertEqual(set(codes[:10]), {400})
        self.assertEqual(codes[10], 429)
        self.assertIn('error', c.post('/api/user/create_user', {}, format='json').data)

    def test_register_and_guest_account_share_a_bucket_but_other_ips_do_not(self):
        c = _client()
        for _ in range(10):
            c.post('/api/user/create_from_guest', {}, format='json', HTTP_X_FORWARDED_FOR='7.7.7.7')
        self.assertEqual(c.post('/api/user/create_user', {}, format='json',
                                HTTP_X_FORWARDED_FOR='7.7.7.7').status_code, 429)
        self.assertEqual(c.post('/api/user/create_user', {}, format='json',
                                HTTP_X_FORWARDED_FOR='8.8.8.8').status_code, 400)

    def test_non_string_json_values_are_4xx_not_500(self):
        c = _client()
        for url, body in (
            ('/api/user/login', {'username': 5, 'password': ['x']}),
            ('/api/user/create_user', {'username': 5, 'password': 7}),
            ('/api/user/create_from_guest', {'email': 5, 'password': 7, 'order_number': 3}),
            ('/api/user/forgot-password/request-code', {'email': 5}),
            ('/api/user/forgot-password/verify-code', {'email': 5, 'code': 6}),
            ('/api/user/forgot-password/reset', {'email': 'a@b.co', 'code': 6, 'new_password': 5,
                                                 'confirm_password': 5}),
        ):
            cache.clear()
            res = c.post(url, body, format='json')
            self.assertLess(res.status_code, 500, (url, res.content))
