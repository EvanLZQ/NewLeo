"""#8: a retry of "Add to Cart" must not make a second pair."""
import threading
import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from Customer.models import ShoppingCart
from Order.models import CompleteSet
from Product.test_availability import make_frame

User = get_user_model()
URL = '/api/order/createcompleteset'
GUEST = 'g' * 43


def client(token=GUEST):
    c = APIClient()
    c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
    if token:
        c.cookies['elw_guest'] = token
    return c


def payload(sku='IDEM-1', **extra):
    body = {'frame': {'sku': sku}, 'sub_total': 20, 'saved_for_later': False}
    body.update(extra)
    return body


def key():
    return str(uuid.uuid4())


class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.frame = make_frame('IDEM-1')


class IdempotencyTests(Base):
    def test_no_key_still_makes_two_rows(self):
        c = client()
        a = c.post(URL, payload(), format='json')
        b = c.post(URL, payload(), format='json')
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        self.assertEqual(CompleteSet.objects.count(), 2)
        self.assertEqual(CompleteSet.objects.filter(add_key__isnull=False).count(), 0)

    def test_first_call_201_stamps_owner_and_hides_key(self):
        k = key()
        res = client().post(URL, payload(idempotency_key=k), format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertFalse(res.data['replayed'])
        self.assertNotIn('add_key', res.data)
        self.assertNotIn('add_fingerprint', res.data)
        row = CompleteSet.objects.get(add_key=k)
        self.assertTrue(row.add_fingerprint)
        self.assertTrue(row.guest_token)

    def test_same_key_same_payload_replays(self):
        c, k = client(), key()
        first = c.post(URL, payload(idempotency_key=k), format='json')
        second = c.post(URL, payload(idempotency_key=k), format='json')
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.data['replayed'])
        self.assertEqual(second.data['id'], first.data['id'])
        self.assertIn('price_check', second.data)
        self.assertEqual(CompleteSet.objects.count(), 1)

    def test_price_only_difference_replays(self):
        c, k = client(), key()
        c.post(URL, payload(idempotency_key=k), format='json')
        res = c.post(URL, payload(idempotency_key=k, sub_total=99,
                                  frontend_price_snapshot={'frame': 1}), format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(CompleteSet.objects.count(), 1)

    def test_replay_price_check_uses_live_price(self):
        c, k = client(), key()
        c.post(URL, payload(idempotency_key=k), format='json')
        type(self.frame).objects.filter(pk=self.frame.pk).update(price='25.00')
        res = c.post(URL, payload(idempotency_key=k), format='json')
        self.assertEqual(res.data['price_check']['backend_sub_total'], 25.0)
        self.assertFalse(res.data['price_check']['match'])

    def test_different_payload_422_nothing_written(self):
        make_frame('IDEM-2')
        c, k = client(), key()
        first = c.post(URL, payload(idempotency_key=k), format='json')
        res = c.post(URL, payload('IDEM-2', idempotency_key=k), format='json')
        self.assertEqual(res.status_code, 422)
        self.assertEqual(res.data['code'], 'idempotency_key_reused')
        self.assertEqual(CompleteSet.objects.count(), 1)
        self.assertEqual(CompleteSet.objects.get().frame.sku, 'IDEM-1')
        self.assertEqual(CompleteSet.objects.get().pk, first.data['id'])

    def test_different_saved_flag_is_a_different_pair(self):
        c, k = client(), key()
        c.post(URL, payload(idempotency_key=k), format='json')
        res = c.post(URL, payload(idempotency_key=k, saved_for_later=True), format='json')
        self.assertEqual(res.status_code, 422)

    def test_malformed_keys_400_nothing_written(self):
        for bad in ('abc', 123, '', str(uuid.uuid1()), True):
            res = client().post(URL, payload(idempotency_key=bad), format='json')
            self.assertEqual(res.status_code, 400, bad)
            self.assertIn('idempotency_key', res.data)
        self.assertEqual(CompleteSet.objects.count(), 0)

    def test_null_key_is_legacy(self):
        res = client().post(URL, payload(idempotency_key=None), format='json')
        self.assertEqual(res.status_code, 201)

    def test_foreign_guest_422_same_body(self):
        k = key()
        client().post(URL, payload(idempotency_key=k), format='json')
        other = client('h' * 43).post(URL, payload(idempotency_key=k), format='json')
        mismatch = client().post(URL, payload('IDEM-1', idempotency_key=k, saved_for_later=True), format='json')
        self.assertEqual(other.status_code, 422)
        self.assertEqual(other.content, mismatch.content)
        self.assertEqual(CompleteSet.objects.count(), 1)

    def test_foreign_user_422(self):
        a = User.objects.create_user(username='a@example.com', email='a@example.com', password='Test-Pass-9182!')
        b = User.objects.create_user(username='b@example.com', email='b@example.com', password='Test-Pass-9182!')
        k = key()
        ca = client(None); ca.force_login(a)
        cb = client(None); cb.force_login(b)
        self.assertEqual(ca.post(URL, payload(idempotency_key=k), format='json').status_code, 201)
        self.assertEqual(cb.post(URL, payload(idempotency_key=k), format='json').status_code, 422)
        self.assertEqual(ca.post(URL, payload(idempotency_key=k), format='json').status_code, 200)

    def test_already_ordered_422(self):
        from Order.models import OrderInfo
        c, k = client(), key()
        c.post(URL, payload(idempotency_key=k), format='json')
        order = OrderInfo.objects.create(order_number='X1', sub_total=20, total_amount=20, refound_amount=0)
        CompleteSet.objects.update(order=order)
        self.assertEqual(c.post(URL, payload(idempotency_key=k), format='json').status_code, 422)

    def test_guest_pair_replays_after_login_and_links_once(self):
        user = User.objects.create_user(username='u@example.com', email='u@example.com', password='Test-Pass-9182!')
        c, k = client(), key()
        first = c.post(URL, payload(idempotency_key=k), format='json')
        c.force_login(user)
        again = c.post(URL, payload(idempotency_key=k, as_account=True), format='json')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.data['id'], first.data['id'])
        cart = ShoppingCart.objects.create()
        user.shopping_cart = cart
        user.save()
        res = c.patch(f'/api/user/update_shopping_cart/{cart.id}',
                      {'add_set_ids': [first.data['id']]}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(cart.eyeglasses_set.count(), 1)
        self.assertEqual(CompleteSet.objects.count(), 1)

    def test_removed_pair_lets_the_key_be_used_again(self):
        c, k = client(), key()
        first = c.post(URL, payload(idempotency_key=k), format='json')
        CompleteSet.objects.filter(pk=first.data['id']).delete()
        self.assertEqual(c.post(URL, payload(idempotency_key=k), format='json').status_code, 201)

    def test_edit_clears_key(self):
        c, k = client(), key()
        first = c.post(URL, payload(idempotency_key=k), format='json')
        res = c.patch(f'/api/order/updatecompleteset/{first.data["id"]}', {'sub_color': 'Red'}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        row = CompleteSet.objects.get(pk=first.data['id'])
        self.assertIsNone(row.add_key)
        self.assertIsNone(row.add_fingerprint)

    def test_lens_not_offered_is_400_and_key_not_spent(self):
        from lens_workflow.pricing import LensNotOffered
        from Order.service.order_service import OrderService
        k = key()
        real = OrderService.calculate_complete_set_sub_total
        with mock.patch.object(OrderService, 'calculate_complete_set_sub_total',
                               side_effect=LensNotOffered('gone')):
            res = client().post(URL, payload(idempotency_key=k), format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(CompleteSet.objects.count(), 0)
        ok = client().post(URL, payload(idempotency_key=k), format='json')
        self.assertEqual(ok.status_code, 201)

    def test_lens_not_offered_on_replay_is_400_not_500(self):
        from lens_workflow.pricing import LensNotOffered
        from Order.service.order_service import OrderService
        k = key()
        c = client()
        self.assertEqual(c.post(URL, payload(idempotency_key=k), format='json').status_code, 201)
        with mock.patch.object(OrderService, 'calculate_complete_set_sub_total',
                               side_effect=LensNotOffered('gone')):
            res = c.post(URL, payload(idempotency_key=k), format='json')
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(CompleteSet.objects.count(), 1)

    def test_unknown_sku_is_400(self):
        res = client().post(URL, payload('NOPE', idempotency_key=key()), format='json')
        self.assertEqual(res.status_code, 400)

    def test_migration_state_is_clean(self):
        from django.core.management import call_command
        call_command('makemigrations', '--check', '--dry-run', verbosity=0)


class ConcurrentSameKeyTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        make_frame('IDEM-1')

    def test_five_threads_same_key_one_pair(self):
        k = key()
        n = 5
        results = [None] * n
        barrier = threading.Barrier(n)

        def work(i):
            try:
                c = client()
                barrier.wait(timeout=10)
                results[i] = c.post(URL, payload(idempotency_key=k), format='json')
            finally:
                connection.close()

        threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        statuses = sorted(r.status_code for r in results)
        self.assertEqual(statuses, [200, 200, 200, 200, 201], [r.content for r in results])
        self.assertEqual(CompleteSet.objects.filter(add_key=k).count(), 1)
        self.assertEqual(len({r.data['id'] for r in results}), 1)
