"""Round 5 fix 5: a pair on a guest pending order enters an account cart only
for the session that owns that order (and then exclusively), and a guest cart
a sign-in merge released refuses late additions even when it was kept."""
import threading
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase

from Customer.models import ShoppingCart
from Order.models import CompleteSet, OrderInfo
from Order.ownership import attach_for_account
from Order.test_add_idempotency import client, payload
from Order.test_fix4 import CREATE, GUEST_CART, SHARED_TOKEN, make_user
from Product.test_availability import make_frame

User = get_user_model()
PENDING = '/api/order/create_pending_guest'
BODY = {'paypal_checkout_version': 2, 'email': 'g@example.com', 'shipping_method': 'Priority Shipping', 'country': 'United States',
        'address_data': {'full_name': 'G', 'phone': '5551234567', 'address': '1 Main', 'city': 'X',
                         'province_state': 'NY', 'country': 'United States', 'post_code': '10001'}}


def cart_of(user):
    user.refresh_from_db()
    return user.shopping_cart


def merge_url(user):
    return f'/api/user/get_user_shopping_cart/{cart_of(user).id}'


class PendingOrderOwnershipTests(TestCase):
    def setUp(self):
        cache.clear()
        make_frame('F5-1')
        self.a = make_user('f5a')
        self.b = make_user('f5b')
        self.s1 = client(SHARED_TOKEN)
        self.s2 = client(SHARED_TOKEN)
        self.pid = self.s1.post(CREATE, payload('F5-1'), format='json').data['id']
        for c in (self.s1, self.s2):
            c.post(GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')

    def pending(self, c):
        res = c.post(PENDING, {**BODY, 'complete_set_ids': [self.pid], 'paypal_checkout_version': 2}, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        return res.data['order_id']

    def test_session_that_owns_the_pending_order_keeps_its_pair_exclusively(self):
        oid = self.pending(self.s1)
        self.s1.force_login(self.a)
        res = self.s1.get(merge_url(self.a))
        self.assertEqual([i['id'] for i in res.data['eyeglasses_set']], [self.pid])
        row = CompleteSet.objects.get(pk=self.pid)
        self.assertEqual((row.created_by, row.order_id, row.guest_token), (self.a, oid, ''))
        # the other guest session lost every hold
        self.assertEqual(ShoppingCart.objects.filter(
            eyeglasses_set=self.pid, customer__isnull=True).count(), 0)
        self.assertEqual(self.s2.get(f'/api/order/completeset/{self.pid}').status_code, 404)
        # the order is released: the pair is the account's, no other account can take it
        self.assertEqual(self.s1.delete(f'/api/order/cancel_pending_guest/{oid}').status_code, 204)
        row = CompleteSet.objects.get(pk=self.pid)
        self.assertEqual((row.created_by, row.order_id), (self.a, None))
        with transaction.atomic():
            self.assertEqual(attach_for_account(self.b, [self.pid]), [])
        res = self.s2.post(GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')
        self.assertEqual(res.data['eyeglasses_set'], [])
        self.assertEqual(CompleteSet.objects.get(pk=self.pid).created_by, self.a)

    def test_session_that_does_not_own_the_order_cannot_bring_the_pair_into_an_account(self):
        self.pending(self.s2)           # s2's order
        self.s1.force_login(self.a)     # s1 only holds the pair in its cart
        res = self.s1.get(merge_url(self.a))
        self.assertEqual(res.data['eyeglasses_set'], [])
        row = CompleteSet.objects.get(pk=self.pid)
        self.assertIsNone(row.created_by)
        self.assertEqual(ShoppingCart.objects.filter(
            eyeglasses_set=self.pid, customer__isnull=False).count(), 0)

    def test_completed_order_pair_is_refused(self):
        oid = self.pending(self.s1)
        OrderInfo.objects.filter(pk=oid).update(payment_status='PAID')
        self.s1.force_login(self.a)
        res = self.s1.get(merge_url(self.a))
        self.assertEqual(res.data['eyeglasses_set'], [])
        self.assertIsNone(CompleteSet.objects.get(pk=self.pid).created_by)


class LateAddIntoRetainedCartTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        make_frame('F5-2')
        self.a = make_user('f5c')
        self.other = make_user('f5d')
        self.guest = client(SHARED_TOKEN)
        self.mine = self.guest.post(CREATE, payload('F5-2'), format='json').data['id']
        self.refused = CompleteSet.objects.create(
            frame_id=CompleteSet.objects.get(pk=self.mine).frame_id, created_by=self.other)
        res = self.guest.post(GUEST_CART, {'action': 'get'}, format='json')
        self.cart_id = self.guest.session['guest_cart_id']
        ShoppingCart.objects.get(pk=self.cart_id).eyeglasses_set.add(self.refused)

    def test_add_that_waited_for_the_merge_is_refused_although_the_cart_was_kept(self):
        from Order import views
        real = views._get_or_create_guest_cart
        resolved, merged = threading.Event(), threading.Event()
        out = {}

        def resolve_then_wait(request):
            cart = real(request)
            resolved.set()
            merged.wait(10)
            return cart

        def adder():
            try:
                with mock.patch.object(views, '_get_or_create_guest_cart', resolve_then_wait):
                    out['res'] = self.guest.post(
                        GUEST_CART, {'action': 'add', 'complete_set_id': self.mine}, format='json')
            finally:
                connection.close()

        t = threading.Thread(target=adder)
        t.start()
        resolved.wait(10)
        # the shopper signs in on the same session: the real merge path
        acct = client(SHARED_TOKEN)
        acct.cookies = self.guest.cookies
        acct.force_login(self.a)
        res = acct.get(merge_url(self.a))
        self.assertEqual(res.status_code, 200)
        merged.set()
        t.join(30)
        res = out['res']
        self.assertEqual(res.status_code, 409, res.content)
        self.assertEqual(res.data['code'], 'guest_cart_closed')
        # the cart was kept (it holds the refused pair) and nothing landed in it
        cart = ShoppingCart.objects.get(pk=self.cart_id)
        self.assertEqual(list(cart.eyeglasses_set.values_list('id', flat=True)), [self.refused.pk])
        # the refused pair is still its owner's, and the shopper's pair is untouched and retryable
        self.assertEqual(CompleteSet.objects.get(pk=self.refused.pk).created_by, self.other)
        self.assertTrue(CompleteSet.objects.filter(pk=self.mine, created_by__isnull=True).exists())
        retry = acct.patch(f'/api/user/update_shopping_cart/{cart_of(self.a).id}',
                           {'add_set_ids': [self.mine]}, format='json')
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertEqual([i['id'] for i in retry.data['eyeglasses_set']], [self.mine])


class ConcurrentPendingOrderAndSignInTests(TransactionTestCase):
    """Round 5 fix 6: the order commits before the session learns its id; a
    sign-in merge overlapping that window must still recover the pair."""

    def setUp(self):
        cache.clear()
        make_frame('F6-1')
        self.a = make_user('f6a')
        self.guest = client(SHARED_TOKEN)
        self.pid = self.guest.post(CREATE, payload('F6-1'), format='json').data['id']
        self.guest.post(GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')

    def test_sign_in_merge_overlapping_the_pending_order_keeps_the_pair(self):
        from Order import views
        real = views._reprice_linked_sets
        attached, go = threading.Event(), threading.Event()
        out = {}

        def pause_after_attach(ids):
            result = real(ids)
            attached.set()
            go.wait(10)
            return result

        def checkout():
            try:
                with mock.patch.object(views, '_reprice_linked_sets', pause_after_attach):
                    out['pending'] = self.guest.post(
                        PENDING, {**BODY, 'complete_set_ids': [self.pid], 'paypal_checkout_version': 2}, format='json')
            finally:
                connection.close()

        acct = client(SHARED_TOKEN)
        acct.cookies = self.guest.cookies
        acct.force_login(self.a)       # session loaded now: no pending order in it yet

        def merge():
            try:
                out['merge'] = acct.get(merge_url(self.a))
            finally:
                connection.close()

        t1 = threading.Thread(target=checkout)
        t1.start()
        attached.wait(10)               # order attached, not yet committed
        t2 = threading.Thread(target=merge)
        t2.start()
        t2.join(1)                      # the merge waits on the pair lock
        go.set()
        t1.join(30)
        t2.join(30)
        self.assertEqual(out['pending'].status_code, 201, out['pending'].content)
        self.assertEqual(out['merge'].status_code, 200)
        oid = out['pending'].data['order_id']
        row = CompleteSet.objects.get(pk=self.pid)
        self.assertEqual((row.created_by, row.order_id), (self.a, oid))
        self.assertEqual([i['id'] for i in out['merge'].data['eyeglasses_set']], [self.pid])
