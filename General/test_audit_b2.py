"""P2-2 / P2-9: newsletter subscribe is validated and throttled; contact tolerates junk."""
from django.core import mail
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from General.models import NewsletterSubscriber


class SubscribeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.c = APIClient()
        self.c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'

    def post(self, email, **extra):
        return self.c.post('/api/general/newsletter/subscribe', {'email': email}, format='json', **extra)

    def test_normal_subscribe_still_works(self):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.post('New@Example.com')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(NewsletterSubscriber.objects.filter(email='new@example.com').exists())
        self.assertEqual(len(mail.outbox), 1)

    def test_non_string_email_is_a_400(self):
        for bad in (12345, ['a@b.co'], {'a': 1}, True, None, 'e' * 300 + '@x.co'):
            res = self.post(bad)
            self.assertEqual(res.status_code, 400, bad)

    def test_ip_throttle_stops_mail_bombing(self):
        with self.captureOnCommitCallbacks(execute=True):
            codes = [self.post('u%d@example.com' % i).status_code for i in range(12)]
        self.assertEqual(codes[:10], [200] * 10)
        self.assertEqual(codes[10:], [429, 429])
        self.assertEqual(len(mail.outbox), 10)
        res = self.post('z@example.com')
        self.assertIn('error', res.data)

    def test_other_client_is_not_affected(self):
        for i in range(10):
            self.post('v%d@example.com' % i, HTTP_X_FORWARDED_FOR='3.3.3.3')
        self.assertEqual(self.post('w@example.com', HTTP_X_FORWARDED_FOR='3.3.3.3').status_code, 429)
        self.assertEqual(self.post('w@example.com', HTTP_X_FORWARDED_FOR='4.4.4.4').status_code, 200)

    def test_contact_form_with_non_strings_is_a_400(self):
        res = self.c.post('/api/general/contact', {'email': 5, 'message': ['x'], 'name': 3}, format='json')
        self.assertEqual(res.status_code, 400)
