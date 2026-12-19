"""Wish list edits: incremental add/remove by id, atomic, old whole-list PATCH still works."""
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase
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

    def test_unknown_id_fails_visibly_and_changes_nothing(self):
        res = self.client.patch(self.url, {'add_product_ids': [self.a.id, 999999]}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['missing'], [999999])
        self.assertEqual(self._ids(), [])  # the known id was not added either

    def test_bad_payload_is_400(self):
        self.client.patch(self.url, {'add_product_ids': [self.a.id]}, format='json')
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

    def _reimported_pair(self):
        """Two ProductInfo rows with one model_number: old (offline) and current (online)."""
        from Product.models import ProductInfo, ProductInstance
        old = _frame('WL-R', '10.00').product
        new = ProductInfo.objects.get(pk=old.pk)
        new.pk = None
        new.save()
        ProductInstance.objects.create(product=new, sku='WL-R-NEW', price='10.00',
                                       color_base_name='black', color_display_name='Black', online=True)
        return old, new

    def test_add_by_old_record_id_resolves_to_the_current_model(self):
        old, new = self._reimported_pair()
        res = self.client.patch(self.url, {'add_product_ids': [old.id]}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual([p['id'] for p in res.data['product']], [new.id])

    def test_remove_by_current_id_also_clears_an_older_record_of_the_model(self):
        old, new = self._reimported_pair()
        WishList.objects.get(pk=self.list_id).product.add(old)  # saved before the re-import
        res = self.client.patch(self.url, {'remove_product_ids': [new.id]}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self._ids(), [])

    def test_other_account_and_anonymous_get_404(self):
        for client in (_client(self.other), _client()):
            res = client.patch(self.url, {'add_product_ids': [self.a.id]}, format='json')
            self.assertEqual(res.status_code, 404)
        self.assertEqual(self._ids(), [])


class WishListConcurrencyTests(TransactionTestCase):
    """Two requests really running at once (separate connections), not one after the other."""

    def test_parallel_adds_of_different_products_both_land(self):
        import threading
        from django.db import connection
        user = User.objects.create_user(username='wlc@example.com', password='test-pass-123')
        products = [_frame(f'WLC-{i}', '10.00').product for i in range(6)]
        list_id = _client(user).get('/api/user/get_user_wish_list').data['id']
        url = f'/api/user/update_wish_list/{list_id}'
        results = []

        def add(pid):
            try:
                results.append(_client(user).patch(url, {'add_product_ids': [pid]}, format='json').status_code)
            finally:
                connection.close()

        threads = [threading.Thread(target=add, args=(p.id,)) for p in products]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, [200] * 6)
        self.assertEqual(WishList.objects.get(pk=list_id).product.count(), 6)
