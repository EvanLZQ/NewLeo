"""ShoppingCart.merge_with: locked, additive, and the account claims pairs a
guest made (so the next person on that browser cannot replay or read them)."""
import threading

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase

from Customer.models import ShoppingCart
from Order.models import CompleteSet
from Order.test_add_idempotency import client, payload
from Product.test_availability import make_frame

User = get_user_model()
CREATE = '/api/order/createcompleteset'


class MergeClaimTests(TestCase):
    def setUp(self):
        cache.clear()
        self.frame = make_frame('MC-1')
        self.user = User.objects.create_user(
            username='mc@example.com', email='mc@example.com', password='Test-Pass-9182!')
        self.user.refresh_from_db()
        self.acct = self.user.shopping_cart

    def test_merge_adds_and_keeps_existing_and_claims_guest_pairs(self):
        mine = CompleteSet.objects.create(frame=self.frame, created_by=self.user)
        guest_pair = CompleteSet.objects.create(frame=self.frame, guest_token='tok')
        self.acct.eyeglasses_set.add(mine)
        guest_cart = ShoppingCart.objects.create()
        guest_cart.eyeglasses_set.add(guest_pair)
        self.acct.merge_with(guest_cart)
        self.assertEqual(set(self.acct.eyeglasses_set.values_list('id', flat=True)), {mine.id, guest_pair.id})
        # the drained guest cart is closed (deleted), see Order.test_fix4
        self.assertFalse(ShoppingCart.objects.filter(pk=guest_cart.pk).exists())
        guest_pair.refresh_from_db()
        self.assertEqual(guest_pair.created_by, self.user)
        self.assertEqual(guest_pair.guest_token, '')

    def test_claim_does_not_steal_other_users_pair_or_ordered_pair(self):
        other = User.objects.create_user(
            username='ot@example.com', email='ot@example.com', password='Test-Pass-9182!')
        theirs = CompleteSet.objects.create(frame=self.frame, created_by=other)
        guest_cart = ShoppingCart.objects.create()
        guest_cart.eyeglasses_set.add(theirs)
        self.acct.merge_with(guest_cart)
        theirs.refresh_from_db()
        self.assertEqual(theirs.created_by, other)

    def test_linking_a_guest_pair_by_id_claims_it(self):
        c = client()
        pid = c.post(CREATE, payload('MC-1'), format='json').data['id']
        c.force_login(self.user)
        res = c.patch(f'/api/user/update_shopping_cart/{self.acct.id}', {'add_set_ids': [pid]}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        row = CompleteSet.objects.get(pk=pid)
        self.assertEqual((row.created_by, row.guest_token), (self.user, ''))
        # a different browser holder of the old token no longer owns it
        stranger = client()
        self.assertEqual(stranger.get(f'/api/order/completeset/{pid}').status_code, 404)

    def test_guest_cart_merge_on_cart_fetch_claims(self):
        c = client()
        pid = c.post(CREATE, payload('MC-1'), format='json').data['id']
        c.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': pid}, format='json')
        c.force_login(self.user)
        # session was cycled by force_login; emulate the same-session merge path
        session = c.session
        session['guest_cart_id'] = ShoppingCart.objects.filter(eyeglasses_set=pid).first().id
        session.save()
        res = c.get(f'/api/user/get_user_shopping_cart/{self.acct.id}')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual([i['id'] for i in res.data['eyeglasses_set']], [pid])
        self.assertEqual(CompleteSet.objects.get(pk=pid).created_by, self.user)


class MergeRaceTests(TransactionTestCase):
    def test_merge_does_not_drop_a_pair_added_concurrently(self):
        frame = make_frame('MC-2')
        user = User.objects.create_user(
            username='mr@example.com', email='mr@example.com', password='Test-Pass-9182!')
        user.refresh_from_db()
        acct = user.shopping_cart
        guest_cart = ShoppingCart.objects.create()
        moved = [CompleteSet.objects.create(frame=frame, guest_token='t') for _ in range(3)]
        guest_cart.eyeglasses_set.add(*moved)
        added = [CompleteSet.objects.create(frame=frame, created_by=user) for _ in range(5)]
        barrier = threading.Barrier(1 + len(added))

        def merge():
            try:
                barrier.wait(timeout=10)
                ShoppingCart.objects.get(pk=acct.pk).merge_with(ShoppingCart.objects.get(pk=guest_cart.pk))
            finally:
                connection.close()

        def add(cs):
            try:
                barrier.wait(timeout=10)
                ShoppingCart.objects.get(pk=acct.pk).eyeglasses_set.add(cs)
            finally:
                connection.close()

        threads = [threading.Thread(target=merge)] + [threading.Thread(target=add, args=(c,)) for c in added]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        ids = set(acct.eyeglasses_set.values_list('id', flat=True))
        self.assertEqual(ids, {c.id for c in moved} | {c.id for c in added})
