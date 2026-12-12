"""P2-10: prescription value ranges, default order, guest throttle and cap race."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from Prescription.models import PrescriptionInfo

import secrets as _secrets

# Throwaway credentials generated per run (no literal secrets in the repo).
TEST_PASSWORD = _secrets.token_urlsafe(16)

User = get_user_model()

GOOD = {'nickname': 'ok', 'sphere_r': '-2.50', 'sphere_l': '-2.25', 'cylinder_r': '-1.00',
        'cylinder_l': '-0.75', 'axis_r': 90, 'axis_l': 180, 'pd_r': 31.5, 'pd_l': 31.5,
        'add_r': '0', 'add_l': '2.50'}


def _client(user=None):
    c = APIClient()
    c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
    if user:
        c.force_login(user)
    return c


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)


class RangeTests(_Base):
    def post(self, **over):
        return _client().post('/api/prescriptions/', {**GOOD, **over}, format='json')

    def test_a_normal_prescription_saves(self):
        self.assertEqual(self.post().status_code, 201)

    def test_everything_the_current_form_can_send_is_accepted(self):
        for over in ({'sphere_r': '-12.00', 'sphere_l': '12.00'},
                     {'cylinder_r': '-6.00', 'cylinder_l': '6.00'},
                     {'axis_r': 0, 'axis_l': 180},
                     {'add_r': '8.00', 'add_l': '0.25'},
                     {'pd_r': 45, 'pd_l': 20}, {'pd_r': 0, 'pd_l': 0},
                     # legacy form allowed cylinder up to +-12
                     {'cylinder_r': '-12.00'},
                     {'sphere_r': None, 'cylinder_r': ''},
                     {'prism': {'vertical_value_r': '5.00', 'vertical_direction_r': 'Up',
                                'horizontal_value_l': '0.50', 'horizontal_direction_l': 'In'}}):
            cache.clear()
            self.assertEqual(self.post(**over).status_code, 201, over)

    def test_absurd_values_are_rejected(self):
        for over in ({'axis_r': 500}, {'axis_l': -1}, {'pd_r': 99999}, {'pd_l': 100.5},
                     {'sphere_r': '99.00'}, {'sphere_l': '-25'}, {'cylinder_r': '13'},
                     {'add_l': '11'}, {'add_r': '-1'}, {'base_r': '400'},
                     {'prism': {'vertical_value_r': '99.00', 'vertical_direction_r': 'Up'}},
                     {'prism': {'vertical_value_r': '-3', 'vertical_direction_r': 'Up'}},
                     {'prism': 'text'}, {'prism': [1]}):
            cache.clear()
            res = self.post(**over)
            self.assertEqual(res.status_code, 400, (over, res.content))
        self.assertEqual(PrescriptionInfo.objects.count(), 0)

    def test_patch_only_checks_what_is_sent(self):
        res = self.post()
        pk = res.data['id']
        c = _client()
        # the same client (session) owns it
        c = APIClient()
        c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        user = User.objects.create_user(username='p@example.com', password=TEST_PASSWORD)
        rx = PrescriptionInfo.objects.create(customer=user, nickname='old', axis_r=Decimal('500'))
        c.force_login(user)
        self.assertEqual(c.patch('/api/prescriptions/%d' % rx.pk, {'nickname': 'renamed'},
                                 format='json').status_code, 200)
        self.assertEqual(c.patch('/api/prescriptions/%d' % rx.pk, {'axis_r': 600},
                                 format='json').status_code, 400)
        self.assertEqual(c.patch('/api/prescriptions/%d' % rx.pk, {'axis_r': 45},
                                 format='json').status_code, 200)

    def test_signed_in_add_prescription_validates_too(self):
        user = User.objects.create_user(username='q@example.com', password=TEST_PASSWORD)
        c = _client(user)
        self.assertEqual(c.post('/api/user/add_prescription', {**GOOD, 'axis_r': 999},
                                format='json').status_code, 400)
        self.assertEqual(c.post('/api/user/add_prescription', GOOD, format='json').status_code, 201)


class OrderingTests(_Base):
    def test_default_order_is_newest_first(self):
        user = User.objects.create_user(username='o@example.com', password=TEST_PASSWORD)
        a = PrescriptionInfo.objects.create(customer=user, nickname='a')
        b = PrescriptionInfo.objects.create(customer=user, nickname='b')
        self.assertEqual(list(PrescriptionInfo.objects.all()), [b, a])
        res = _client(user).get('/api/prescriptions/')
        self.assertEqual([r['nickname'] for r in res.data], ['b', 'a'])


class GuestThrottleAndCapTests(_Base):
    def test_guest_creates_are_limited_per_ip_even_with_fresh_cookies(self):
        codes = []
        for _ in range(31):
            codes.append(_client().post('/api/prescriptions/', GOOD, format='json').status_code)
        self.assertEqual(set(codes[:30]), {201})            # new browser each time: cap never hit
        self.assertEqual(codes[30], 429)

    def test_reads_and_signed_in_users_are_not_throttled(self):
        for _ in range(35):
            _client().post('/api/prescriptions/', GOOD, format='json')
        user = User.objects.create_user(username='u@example.com', password=TEST_PASSWORD)
        c = _client(user)
        self.assertEqual(c.get('/api/prescriptions/').status_code, 200)
        self.assertEqual(c.post('/api/prescriptions/', GOOD, format='json').status_code, 201)

    def test_nine_cap_still_holds_for_one_browser(self):
        c = _client()
        for _ in range(9):
            self.assertEqual(c.post('/api/prescriptions/', GOOD, format='json').status_code, 201)
        res = c.post('/api/prescriptions/', GOOD, format='json')
        self.assertEqual((res.status_code, res.data['code']), (400, 'prescription_limit_reached'))

    def test_guest_creates_take_a_per_token_advisory_lock(self):
        c = _client()
        c.post('/api/prescriptions/', GOOD, format='json')       # mints the guest token
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            c.post('/api/prescriptions/', GOOD, format='json')
        self.assertTrue(any('pg_advisory_xact_lock' in q['sql'] for q in ctx.captured_queries))
