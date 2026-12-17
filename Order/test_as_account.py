"""#9: an expired session on a signed-in add answers 403 with a stable code
and writes nothing; CSRF failures carry their own code."""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from Order.models import CompleteSet
from Order.test_add_idempotency import client, key, payload
from Product.test_availability import make_frame

User = get_user_model()
CREATE = '/api/order/createcompleteset'


class AsAccountTests(TestCase):
    def setUp(self):
        cache.clear()
        make_frame('IDEM-1')
        self.user = User.objects.create_user(
            username='as@example.com', email='as@example.com', password='Test-Pass-9182!')

    def test_anonymous_as_account_is_403_with_code_and_no_writes(self):
        res = client().post(CREATE, payload(as_account=True, idempotency_key=key()), format='json')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data['code'], 'not_authenticated')
        self.assertEqual(CompleteSet.objects.count(), 0)

    def test_403_happens_even_when_the_key_would_replay(self):
        c, k = client(), key()
        self.assertEqual(c.post(CREATE, payload(idempotency_key=k), format='json').status_code, 201)
        res = c.post(CREATE, payload(as_account=True, idempotency_key=k), format='json')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(CompleteSet.objects.count(), 1)

    def test_signed_in_as_account_creates_for_the_account(self):
        c = client(None)
        c.force_login(self.user)
        res = c.post(CREATE, payload(as_account=True, idempotency_key=key()), format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(CompleteSet.objects.get().created_by, self.user)

    def test_without_flag_anonymous_still_creates_as_guest(self):
        self.assertEqual(client().post(CREATE, payload(), format='json').status_code, 201)

    def test_string_true_counts(self):
        res = client().post(CREATE, payload(as_account='true'), format='json')
        self.assertEqual(res.status_code, 403)


class ErrorCodeTests(TestCase):
    def test_anonymous_cart_patch_has_not_authenticated_code(self):
        res = APIClient().patch('/api/user/update_shopping_cart/1', {}, format='json')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data['code'], 'not_authenticated')
        self.assertIn('detail', res.data)

    def test_csrf_failure_has_csrf_failed_code_and_is_not_auth(self):
        user = User.objects.create_user(
            username='cs@example.com', email='cs@example.com', password='Test-Pass-9182!')
        c = APIClient(enforce_csrf_checks=True)
        c.force_login(user)
        res = c.patch(f'/api/user/update_shopping_cart/{user.shopping_cart_id}',
                      {'add_set_ids': []}, format='json')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data['code'], 'csrf_failed')
        self.assertTrue(res.data['detail'].startswith('CSRF Failed'))

    def test_other_errors_keep_their_bodies(self):
        res = client().post(CREATE, {'frame': 'x'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertNotIn('code', res.data)
