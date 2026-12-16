"""Wish list edits: incremental add/remove by id, atomic, old whole-list PATCH still works."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from Customer.models import WishList
from Order.tests import _frame

User = get_user_model()


def _client(user=None):
    c = APIClient()
    c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
    if user is not None:
        c.force_login(user)
    return c


class WishListIncrementalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='wl@example.com', password='test-pass-123')
        self.other = User.objects.create_user(username='wl2@example.com', password='test-pass-123')
        self.a = _frame('WL-A', '10.00').product
        self.b = _frame('WL-B', '11.00').product
        self.c = _frame('WL-C', '12.00').product
        self.client = _client(self.user)
        self.list_id = self.client.get('/api/user/get_user_wish_list').data['id']
        self.url = f'/api/user/update_wish_list/{self.list_id}'

    def _ids(self):
        return sorted(WishList.objects.get(pk=self.list_id).product.values_list('model_number', flat=True))

    def test_add_then_add_keeps_both(self):
        # two "tabs" that never saw each other's change: both survive
        self.assertEqual(self.client.patch(self.url, {'add_product_ids': [self.a.id]}, format='json').status_code, 200)
        res = self.client.patch(self.url, {'add_product_ids': [self.b.id]}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self._ids(), ['WL-A', 'WL-B'])
        self.assertEqual(sorted(p['model_number'] for p in res.data['product']), ['WL-A', 'WL-B'])

    def test_add_is_idempotent_and_remove_touches_only_that_id(self):
        for _ in range(2):
            self.client.patch(self.url, {'add_product_ids': [self.a.id, self.b.id]}, format='json')
        self.assertEqual(self._ids(), ['WL-A', 'WL-B'])
        res = self.client.patch(self.url, {'remove_product_ids': [self.a.id, self.c.id]}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self._ids(), ['WL-B'])

    def test_unknown_ids_are_ignored_and_bad_payload_is_400(self):
        res = self.client.patch(self.url, {'add_product_ids': [999999, self.a.id]}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self._ids(), ['WL-A'])
        for bad in ({'add_product_ids': 'x'}, {'remove_product_ids': [True]}, {'add_product_ids': [{'id': 1}]}):
            self.assertEqual(self.client.patch(self.url, bad, format='json').status_code, 400)
        self.assertEqual(self._ids(), ['WL-A'])

    def test_ids_win_over_a_stale_snapshot_sent_alongside(self):
        self.client.patch(self.url, {'add_product_ids': [self.a.id]}, format='json')
        stale = [{'model_number': 'WL-C'}]
        res = self.client.patch(self.url, {'product': stale, 'add_product_ids': [self.b.id]}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self._ids(), ['WL-A', 'WL-B'])

    def test_legacy_whole_list_patch_still_replaces(self):
        self.client.patch(self.url, {'add_product_ids': [self.a.id]}, format='json')
        res = self.client.patch(self.url, {'product': [{'model_number': 'WL-B'}, {'model_number': 'WL-C'}]}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(self._ids(), ['WL-B', 'WL-C'])

    def test_patch_without_product_key_leaves_the_list_alone(self):
        self.client.patch(self.url, {'add_product_ids': [self.a.id]}, format='json')
        res = self.client.patch(self.url, {}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self._ids(), ['WL-A'])

    def test_unresolvable_model_in_legacy_patch_does_not_wipe_the_list(self):
        self.client.patch(self.url, {'add_product_ids': [self.a.id]}, format='json')
        res = self.client.patch(self.url, {'product': [{'model_number': 'NOPE'}]}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self._ids(), ['WL-A'])

    def test_other_account_and_anonymous_get_404(self):
        for client in (_client(self.other), _client()):
            res = client.patch(self.url, {'add_product_ids': [self.a.id]}, format='json')
            self.assertEqual(res.status_code, 404)
        self.assertEqual(self._ids(), [])
