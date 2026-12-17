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

    def test_blank_header_is_malformed_not_absent(self):
        self.assertChanged(as_user(self.a).post(CREATE, payload(), format='json', **hdr('')))
        self.assertChanged(as_user(self.a).post(CREATE, payload(), format='json', **hdr('   ')))
        self.assertEqual(CompleteSet.objects.count(), 0)

    def test_overlong_digit_string_is_refused_not_a_500(self):
        self.assertChanged(as_user(self.a).post(CREATE, payload(), format='json', **hdr('9' * 5000)))
        self.assertChanged(as_user(self.a).post(CREATE, payload(), format='json', **hdr('1' * 19)))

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


class ReviewContactTests(Base):
    """P1-5 review finding 1: a review / contact message written from a stale tab must not land as B."""

    def setUp(self):
        super().setUp()
        from Order.tests import _frame
        from Review.tests import make_order
        self.frame = _frame('RV-GUARD-1', '30.00')
        make_order(self.frame, customer=self.b, status='DELIVERED')
        self.url = f'/api/reviews/product/{self.frame.product.model_number}'
        self.body = {'rating': 5, 'title': 'Love these frames',
                     'content': 'Light, comfortable and the color is exactly as pictured.'}

    def test_review_from_a_stale_tab_is_refused_and_nothing_saved(self):
        from Product.models import ProductReview
        res = as_user(self.b).post(self.url, self.body, format='json', **hdr(self.a.pk))
        self.assertChanged(res)
        self.assertEqual(ProductReview.objects.count(), 0)

    def test_review_same_account_and_no_header_work(self):
        from Product.models import ProductReview
        self.assertEqual(as_user(self.b).post(self.url, self.body, format='json', **hdr(self.b.pk)).status_code, 201)
        self.assertEqual(ProductReview.objects.count(), 1)

    def test_review_signed_out_keeps_the_sign_in_answer(self):
        self.assertEqual(client().post(self.url, self.body, format='json', **hdr(self.a.pk)).status_code, 401)

    def test_contact_from_a_stale_tab_is_refused_before_counter_and_write(self):
        from Customer.models import CustomerMessage
        body = {'name': 'A', 'email': 'a@example.com', 'message': 'hello'}
        res = as_user(self.b).post('/api/general/contact', body, format='json', **hdr(self.a.pk))
        self.assertChanged(res)
        self.assertEqual(CustomerMessage.objects.count(), 0)
        self.assertEqual(as_user(self.b).post('/api/general/contact', body, format='json', **hdr(self.b.pk)).status_code, 201)
        self.assertEqual(CustomerMessage.objects.get().customer_id, self.b.pk)

    def test_contact_guest_without_header_unchanged(self):
        body = {'name': 'G', 'email': 'g@example.com', 'message': 'hello'}
        self.assertEqual(client().post('/api/general/contact', body, format='json').status_code, 201)


class PrescriptionWishlistLogoutTests(Base):
    def test_prescription_list_get_does_not_hand_guest_rows_to_the_wrong_account(self):
        from Order.ownership import BROWSER_TOKEN_COOKIE
        token = 'g' * 43
        guest = client(token)
        rid = guest.post('/api/prescriptions/', dict(sphere_r='-2.00', sphere_l='-2.25', cylinder_r='0', cylinder_l='0',
                                                    axis_r='0', pd_r='31.5', pd_l='31.5', nickname='g'),
                         format='json').data['id']
        c = as_user(self.b, token)
        self.assertChanged(c.get('/api/prescriptions/', **hdr(self.a.pk)))
        rx = PrescriptionInfo.objects.get(id=rid)
        self.assertIsNone(rx.customer_id)
        self.assertTrue(rx.guest_token)
        res = c.get('/api/prescriptions/', **hdr(self.b.pk))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(PrescriptionInfo.objects.get(id=rid).customer_id, self.b.pk)

    def test_wishlist_get_does_not_create_one_for_the_wrong_account(self):
        from django.db.models import Q
        from Customer.models import WishList
        User.objects.filter(pk=self.b.pk).update(wish_list=None)
        before = WishList.objects.count()
        self.assertChanged(as_user(self.b).get('/api/user/get_user_wish_list', **hdr(self.a.pk)))
        self.assertEqual(WishList.objects.count(), before)
        self.b.refresh_from_db()
        self.assertIsNone(self.b.wish_list_id)
        self.assertEqual(as_user(self.b).get('/api/user/get_user_wish_list', **hdr(self.b.pk)).status_code, 200)

    def test_logout_from_a_stale_tab_does_not_log_b_out_or_revoke_tokens(self):
        from unittest import mock
        c = as_user(self.b)
        with mock.patch('Customer.views.revoke_oauth_tokens') as revoke:
            self.assertChanged(c.post('/api/user/logout', {}, format='json', **hdr(self.a.pk)))
            revoke.assert_not_called()
        self.assertEqual(c.get('/api/user/check_credential').status_code, 200)
        with mock.patch('Customer.views.revoke_oauth_tokens') as revoke:
            self.assertEqual(c.post('/api/user/logout', {}, format='json', **hdr(self.b.pk)).status_code, 200)
            revoke.assert_called_once()
        self.assertEqual(c.get('/api/user/check_credential').status_code, 403)

    def test_logout_when_already_signed_out_is_idempotent_not_a_prompt(self):
        self.assertEqual(client().post('/api/user/logout', {}, format='json', **hdr(self.a.pk)).status_code, 200)


class ThrottleBeforeGuardTests(Base):
    """P1-5 round 2: a refused stale-tab request must not use up the signed-in account's throttle quota."""

    class limit:
        def __init__(self, cls, rate):
            self.cls, self.rate = cls, rate

        def __enter__(self):
            self.old = self.cls.__dict__.get('rate', None)
            self.cls.rate = self.rate
            cache.clear()

        def __exit__(self, *exc):
            if self.old is None:
                del self.cls.rate
            else:
                self.cls.rate = self.old
            cache.clear()

    def test_create_pair_stale_requests_do_not_consume_quota_or_429(self):
        from Leoptique.throttles import CompleteSetCreateThrottle
        c = as_user(self.b)
        with self.limit(CompleteSetCreateThrottle, '2/hour'):
            for _ in range(5):
                self.assertChanged(c.post(CREATE, payload(as_account=True, idempotency_key=key()), format='json',
                                          **hdr(self.a.pk)))
            codes = [c.post(CREATE, payload(as_account=True, idempotency_key=key()), format='json',
                            **hdr(self.b.pk)).status_code for _ in range(3)]
        self.assertEqual(codes, [201, 201, 429])

    def test_create_pending_stale_requests_do_not_consume_quota(self):
        from Leoptique.throttles import CreatePendingThrottle, GuardedCreatePendingThrottle
        c = as_user(self.b)
        with self.limit(CreatePendingThrottle, '1/hour'), self.limit(GuardedCreatePendingThrottle, '1/hour'):
            for _ in range(4):
                self.assertChanged(c.post('/api/order/create_pending', {}, format='json', **hdr(self.a.pk)))
            first = c.post('/api/order/create_pending', {}, format='json', **hdr(self.b.pk))
            second = c.post('/api/order/create_pending', {}, format='json', **hdr(self.b.pk))
        self.assertNotEqual(first.status_code, 429)   # B's quota was untouched by the four stale calls
        self.assertEqual(second.status_code, 429)

    def test_avatar_and_prescription_upload_stale_requests_do_not_consume_quota(self):
        from Customer.views import AvatarUploadThrottle
        from Prescription.views import _UserUploadThrottle
        for url, cls in (('/api/user/upload_avatar', AvatarUploadThrottle),
                         ('/api/prescriptions/upload', _UserUploadThrottle)):
            with self.subTest(url=url), self.limit(cls, '1/hour'):
                c = as_user(self.b)
                for _ in range(3):
                    self.assertChanged(c.post(url, {}, format='multipart', **hdr(self.a.pk)))
                ok = c.post(url, {}, format='multipart', **hdr(self.b.pk))
                again = c.post(url, {}, format='multipart', **hdr(self.b.pk))
                self.assertNotEqual(ok.status_code, 429)
                self.assertEqual(again.status_code, 429)

    def test_a_bogus_header_does_not_bypass_the_throttle_on_the_guest_order_view(self):
        from Leoptique.throttles import CreatePendingThrottle
        c = as_user(self.b)
        with self.limit(CreatePendingThrottle, '1/hour'):
            codes = [c.post('/api/order/create_pending_guest', {}, format='json', **hdr(self.a.pk)).status_code
                     for _ in range(3)]
        self.assertEqual(codes[-1], 429)
