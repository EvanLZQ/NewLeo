"""P1-5 C: X-Expected-Account guard, and the identity B reads."""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from Order.models import CompleteSet
from Order.test_add_idempotency import client, key, payload
from Prescription.models import PrescriptionInfo
from Product.test_availability import make_frame

User = get_user_model()
CREATE = '/api/order/createcompleteset'
PASSWORD = 'Test-Pass-9182!'


def as_user(user, token='g' * 43):
    c = client(token)
    c.force_login(user)
    return c


def hdr(value):
    return {'HTTP_X_EXPECTED_ACCOUNT': str(value)}


class Base(TestCase):
    def setUp(self):
        cache.clear()
        make_frame('IDEM-1')
        self.a = User.objects.create_user(username='a@example.com', email='a@example.com', password=PASSWORD)
        self.b = User.objects.create_user(username='b@example.com', email='b@example.com', password=PASSWORD)

    def assertChanged(self, res):
        self.assertEqual(res.status_code, 409, getattr(res, 'data', None))
        self.assertEqual(res.data['code'], 'account_changed')


class CreatePairTests(Base):
    def test_other_account_is_refused_before_any_write_and_key_stays_usable(self):
        k = key()
        c = as_user(self.b)
        res = c.post(CREATE, payload(as_account=True, idempotency_key=k), format='json', **hdr(self.a.pk))
        self.assertChanged(res)
        self.assertEqual(CompleteSet.objects.count(), 0)
        self.assertEqual(self.b.shopping_cart.eyeglasses_set.count(), 0)
        # the same key, sent by the page that really is B, still works once
        ok = c.post(CREATE, payload(as_account=True, idempotency_key=k), format='json', **hdr(self.b.pk))
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(CompleteSet.objects.count(), 1)

    def test_same_account_and_no_header_work(self):
        c = as_user(self.a)
        self.assertEqual(c.post(CREATE, payload(as_account=True, idempotency_key=key()), format='json',
                                **hdr(self.a.pk)).status_code, 201)
        self.assertEqual(c.post(CREATE, payload(as_account=True, idempotency_key=key()), format='json').status_code, 201)

    def test_replay_of_an_existing_key_is_also_refused_for_the_wrong_account(self):
        k = key()
        c = as_user(self.a)
        self.assertEqual(c.post(CREATE, payload(idempotency_key=k), format='json', **hdr(self.a.pk)).status_code, 201)
        self.assertChanged(c.post(CREATE, payload(idempotency_key=k), format='json', **hdr(self.b.pk)))

    def test_signed_out_with_as_account_keeps_the_round5_403(self):
        res = client().post(CREATE, payload(as_account=True), format='json', **hdr(self.a.pk))
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data['code'], 'not_authenticated')

    def test_signed_out_without_as_account_is_account_changed(self):
        res = client().post(CREATE, payload(), format='json', **hdr(self.a.pk))
        self.assertChanged(res)
        self.assertEqual(res.data['reason'], 'signed_out')
        self.assertEqual(CompleteSet.objects.count(), 0)

    def test_malformed_value_is_refused(self):
        for bad in ('abc', '1.5', '-3', 'guest', '１２'):
            self.assertChanged(as_user(self.a).post(CREATE, payload(), format='json', **hdr(bad)))
        self.assertEqual(CompleteSet.objects.count(), 0)

    def test_blank_header_is_treated_as_absent(self):
        self.assertEqual(as_user(self.a).post(CREATE, payload(), format='json', **hdr('')).status_code, 201)

    def test_guest_without_header_unchanged(self):
        self.assertEqual(client().post(CREATE, payload(idempotency_key=key()), format='json').status_code, 201)


class PairEditTests(Base):
    def setUp(self):
        super().setUp()
        c = as_user(self.a)
        self.pair_id = c.post(CREATE, payload(as_account=True), format='json').data['id']
        self.a.refresh_from_db()
        c.patch(f'/api/user/update_shopping_cart/{self.a.shopping_cart_id}',
                {'add_set_ids': [self.pair_id]}, format='json')

    def test_update_save_for_later_and_delete_refused_for_other_account(self):
        # session now belongs to B, the page still believes A
        c = as_user(self.b)
        res = c.patch(f'/api/order/updatecompleteset/{self.pair_id}', {'saved_for_later': True},
                      format='json', **hdr(self.a.pk))
        self.assertChanged(res)
        self.assertChanged(c.delete(f'/api/order/deletecompleteset/{self.pair_id}', **hdr(self.a.pk)))
        self.assertTrue(CompleteSet.objects.filter(pk=self.pair_id, saved_for_later=False).exists())

    def test_cart_add_remove_and_legacy_patch_refused(self):
        c = as_user(self.b)
        self.b.refresh_from_db()
        cart = f'/api/user/update_shopping_cart/{self.b.shopping_cart_id}'
        for body in ({'add_set_ids': [self.pair_id]}, {'remove_set_ids': [self.pair_id]}, {'eyeglasses_set': []}):
            self.assertChanged(c.patch(cart, body, format='json', **hdr(self.a.pk)))
        self.assertEqual(self.b.shopping_cart.eyeglasses_set.count(), 0)
        self.assertEqual(self.a.shopping_cart.eyeglasses_set.count(), 1)

    def test_cart_create_and_get_refused(self):
        c = as_user(self.b)
        self.assertChanged(c.post('/api/user/create_shopping_cart', {}, format='json', **hdr(self.a.pk)))
        self.assertChanged(c.get(f'/api/user/get_user_shopping_cart/{self.a.shopping_cart_id}', **hdr(self.a.pk)))

    def test_same_account_passes_through(self):
        c = as_user(self.a)
        res = c.patch(f'/api/order/updatecompleteset/{self.pair_id}', {'saved_for_later': True},
                      format='json', **hdr(self.a.pk))
        self.assertEqual(res.status_code, 200)


class OtherWritesTests(Base):
    def test_wish_list_prescription_address_profile_refused(self):
        c = as_user(self.b)
        h = hdr(self.a.pk)
        calls = [
            ('post', '/api/user/add_wish_list', {}),
            ('patch', '/api/user/update_wish_list/1', {'add_product_ids': [1]}),
            ('post', '/api/prescriptions/', {}),
            ('patch', '/api/prescriptions/1', {}),
            ('delete', '/api/prescriptions/1', None),
            ('post', '/api/user/add_prescription', {}),
            ('post', '/api/user/add_address', {}),
            ('patch', '/api/user/update_address/1', {}),
            ('delete', '/api/user/delete_address/1', None),
            ('patch', '/api/user/profile_update', {'first_name': 'X'}),
            ('post', '/api/order/validate_coupon', {'code': 'X', 'complete_set_ids': []}),
            ('post', '/api/order/create_pending', {}),
            ('post', '/api/order/confirm_payment', {}),
            ('delete', '/api/order/cancel_pending/1', None),
            ('post', '/api/order/attach_paypal_order', {}),
        ]
        for method, url, body in calls:
            res = getattr(c, method)(url, body, format='json', **h) if body is not None else getattr(c, method)(url, **h)
            with self.subTest(url=url):
                self.assertChanged(res)
        self.b.refresh_from_db()
        self.assertEqual(self.b.first_name, '')
        self.assertEqual(PrescriptionInfo.objects.count(), 0)


class IdentityReadTests(Base):
    def test_check_credential_returns_the_account(self):
        res = as_user(self.a).get('/api/user/check_credential')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data, {'account': self.a.pk})
        self.assertEqual(client().get('/api/user/check_credential').status_code, 403)

    def test_csrf_returns_account_or_null_and_is_not_cached(self):
        res = as_user(self.a).get('/api/csrf/')
        self.assertEqual(res.json()['account'], self.a.pk)
        self.assertIn('no-store', res['Cache-Control'])
        self.assertIsNone(client().get('/api/csrf/').json()['account'])

    def test_login_returns_the_account(self):
        res = APIClient().post('/api/user/login', {'username': 'b@example.com', 'password': PASSWORD}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['account'], self.b.pk)

    def test_same_user_after_relogin_still_matches(self):
        c = as_user(self.a)
        c.post('/api/user/logout', {}, format='json')
        c.post('/api/user/login', {'username': 'a@example.com', 'password': PASSWORD}, format='json')
        self.assertEqual(c.post(CREATE, payload(), format='json', **hdr(self.a.pk)).status_code, 201)

    def test_cors_preflight_allows_the_header(self):
        res = APIClient().options(CREATE, HTTP_ORIGIN='https://www.eyelovewear.com',
                                  HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
                                  HTTP_ACCESS_CONTROL_REQUEST_HEADERS='x-expected-account,x-csrftoken')
        self.assertIn('x-expected-account', res['Access-Control-Allow-Headers'])
