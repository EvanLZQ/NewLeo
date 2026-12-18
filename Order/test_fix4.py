"""Round 5 fix 4: a claimed pair is revoked from every guest session, edits and
deletes are locked and re-authorized, a drained guest cart is closed, and the
coupon preview prices the pairs as the cart and checkout do."""
import threading
import time
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase

from Customer.models import ShoppingCart
from Order.models import CompleteSet
from Order.ownership import attach_for_account
from Order.test_add_idempotency import client, payload
from Product.models import ProductInstance
from Product.test_availability import make_frame

User = get_user_model()
CREATE = '/api/order/createcompleteset'
GUEST_CART = '/api/order/guest_cart'
SHARED_TOKEN = 'shared-browser-token-0123456789abcdefghij'


def make_user(name):
    u = User.objects.create_user(username=f'{name}@example.com', email=f'{name}@example.com',
                                 password='Test-Pass-9182!')
    u.refresh_from_db()
    return u


class TwoSessionOwnershipTests(TestCase):
    """Two Django sessions share one browser guest token and each lists the
    same unclaimed pair in its own guest cart. Account A claims it."""

    def setUp(self):
        cache.clear()
        make_frame('F4-1')
        self.a = make_user('f4a')
        self.s1 = client(SHARED_TOKEN)
        self.s2 = client(SHARED_TOKEN)
        self.pid = self.s1.post(CREATE, payload('F4-1'), format='json').data['id']
        for c in (self.s1, self.s2):
            res = c.post(GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')
            self.assertEqual([i['id'] for i in res.data['eyeglasses_set']], [self.pid])
        self.assertEqual(ShoppingCart.objects.filter(eyeglasses_set=self.pid).count(), 2)

    def claim(self):
        with transaction.atomic():
            self.assertEqual(attach_for_account(self.a, [self.pid]), [self.pid])

    def test_claim_removes_the_pair_from_other_guest_carts(self):
        self.claim()
        self.assertEqual(ShoppingCart.objects.filter(eyeglasses_set=self.pid).count(), 0)

    def test_losing_session_cannot_read_edit_delete_replay_or_check_out(self):
        self.claim()
        url = f'/api/order/completeset/{self.pid}'
        self.assertEqual(self.s2.get(url).status_code, 404)
        self.assertEqual(self.s2.patch(f'/api/order/updatecompleteset/{self.pid}',
                                       {'saved_for_later': True}, format='json').status_code, 404)
        self.assertEqual(self.s2.delete(f'/api/order/deletecompleteset/{self.pid}').status_code, 404)
        res = self.s2.post(GUEST_CART, {'action': 'get'}, format='json')
        self.assertEqual(res.data['eyeglasses_set'], [])
        res = self.s2.post(GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')
        self.assertEqual(res.data['eyeglasses_set'], [])
        self.assertEqual(ShoppingCart.objects.filter(eyeglasses_set=self.pid).count(), 0)
        row = CompleteSet.objects.get(pk=self.pid)
        self.assertEqual((row.created_by, row.saved_for_later), (self.a, False))

    def test_membership_alone_is_not_access_even_if_a_row_survives(self):
        """Defence in depth: a cart row that was not removed still grants
        nothing once the pair is claimed (and is not listed)."""
        CompleteSet.objects.filter(pk=self.pid).update(created_by=self.a, guest_token='')
        self.assertEqual(self.s2.get(f'/api/order/completeset/{self.pid}').status_code, 404)
        res = self.s2.post(GUEST_CART, {'action': 'get'}, format='json')
        self.assertEqual(res.data['eyeglasses_set'], [])
        self.assertEqual(Decimal(str(res.data['active_subtotal'])), Decimal('0'))
        self.assertEqual(res.data['bogo_free_item_ids'], [])


class StaleEditTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        make_frame('F4-2')
        self.a = make_user('f4b')
        self.guest = client(SHARED_TOKEN)
        self.pid = self.guest.post(CREATE, payload('F4-2'), format='json').data['id']

    def _race(self, request_fn):
        """The claim holds the pair lock; the guest request starts meanwhile."""
        locked = threading.Event()
        out = {}

        def claimer():
            try:
                with transaction.atomic():
                    attach_for_account(self.a, [self.pid])
                    locked.set()
                    time.sleep(1.0)
            finally:
                connection.close()

        def guest():
            try:
                locked.wait(10)
                out['res'] = request_fn(self.guest)
            finally:
                connection.close()

        threads = [threading.Thread(target=claimer), threading.Thread(target=guest)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        return out['res']

    def test_concurrent_guest_edit_cannot_undo_the_claim(self):
        res = self._race(lambda c: c.patch(f'/api/order/updatecompleteset/{self.pid}',
                                           {'saved_for_later': True}, format='json'))
        self.assertEqual(res.status_code, 404, getattr(res, 'content', b''))
        row = CompleteSet.objects.get(pk=self.pid)
        self.assertEqual(row.created_by, self.a)
        self.assertEqual(row.guest_token, '')
        self.assertFalse(row.saved_for_later)

    def test_concurrent_guest_delete_cannot_remove_a_claimed_pair(self):
        res = self._race(lambda c: c.delete(f'/api/order/deletecompleteset/{self.pid}'))
        self.assertEqual(res.status_code, 404)
        self.assertTrue(CompleteSet.objects.filter(pk=self.pid, created_by=self.a).exists())

    def test_concurrent_guest_add_to_cart_is_refused_after_the_claim(self):
        cart = ShoppingCart.objects.create()
        with mock.patch('Order.views._get_or_create_guest_cart', return_value=cart):
            res = self._race(lambda c: c.post(
                GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json'))
        self.assertEqual(res.data['eyeglasses_set'], [])
        self.assertEqual(cart.eyeglasses_set.count(), 0)


class GuestAddVersusMergeTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        make_frame('F4-3')
        self.user = make_user('f4c')
        self.guest = client(SHARED_TOKEN)
        self.pid = self.guest.post(CREATE, payload('F4-3'), format='json').data['id']
        self.cart = ShoppingCart.objects.create()

    def test_add_that_resolved_the_cart_before_the_merge_is_not_confirmed_into_a_dead_cart(self):
        locked = threading.Event()
        out = {}
        acct = self.user.shopping_cart

        def merger():
            try:
                with transaction.atomic():
                    ShoppingCart.objects.select_for_update().get(pk=self.cart.pk)
                    locked.set()
                    time.sleep(1.0)
                    acct.merge_with(ShoppingCart.objects.get(pk=self.cart.pk))
            finally:
                connection.close()

        def adder():
            try:
                locked.wait(10)
                with mock.patch('Order.views._get_or_create_guest_cart', return_value=self.cart):
                    out['res'] = self.guest.post(
                        GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')
            finally:
                connection.close()

        threads = [threading.Thread(target=merger), threading.Thread(target=adder)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        res = out['res']
        self.assertEqual(res.status_code, 409, res.content)
        self.assertEqual(res.data['code'], 'guest_cart_closed')
        self.assertFalse(ShoppingCart.objects.filter(pk=self.cart.pk).exists())
        # nothing was added anywhere, and nothing is lost: the pair is still the guest's own
        self.assertEqual(ShoppingCart.objects.filter(eyeglasses_set=self.pid).count(), 0)
        self.assertTrue(CompleteSet.objects.filter(pk=self.pid, created_by__isnull=True).exists())

    def test_merge_closes_a_drained_guest_cart_but_keeps_one_that_still_holds_something(self):
        acct = self.user.shopping_cart
        mine = CompleteSet.objects.create(frame=ProductInstance.objects.get(sku='F4-3'), guest_token='t')
        self.cart.eyeglasses_set.add(mine)
        acct.merge_with(self.cart)
        self.assertFalse(ShoppingCart.objects.filter(pk=self.cart.pk).exists())
        other = make_user('f4d')
        theirs = CompleteSet.objects.create(frame=ProductInstance.objects.get(sku='F4-3'), created_by=other)
        kept = ShoppingCart.objects.create()
        kept.eyeglasses_set.add(theirs)
        acct.merge_with(kept)
        self.assertTrue(ShoppingCart.objects.filter(pk=kept.pk).exists())
        self.assertEqual(list(kept.eyeglasses_set.values_list('id', flat=True)), [theirs.id])


class CheckoutRecheckTests(TestCase):
    def test_ownership_is_judged_again_after_the_rows_are_locked(self):
        from Order import views
        cache.clear()
        make_frame('F4-5')
        c = client(SHARED_TOKEN)
        pid = c.post(CREATE, payload('F4-5'), format='json').data['id']
        real = views.CompleteSet.objects.select_for_update

        def claim_then_lock(*a, **k):
            # a competing account claims the pair between the first check and the lock
            CompleteSet.objects.filter(pk=pid).update(created_by=make_user('f4e'), guest_token='')
            return real(*a, **k)

        body = {'complete_set_ids': [pid], 'email': 'g@example.com', 'shipping_method': 'Priority Shipping',
                'country': 'United States',
                'address_data': {'full_name': 'G', 'phone': '5551234567', 'address': '1 Main', 'city': 'X',
                                 'province_state': 'NY', 'country': 'United States', 'post_code': '10001'}}
        with mock.patch.object(views.CompleteSet.objects, 'select_for_update', side_effect=claim_then_lock):
            res = c.post('/api/order/create_pending_guest', {**body, 'paypal_checkout_version': 2}, format='json')
        self.assertEqual(res.status_code, 403, res.content)


class CouponPreviewCurrentPriceTests(TestCase):
    def test_percentage_coupon_preview_uses_the_current_price_not_the_stored_one(self):
        from General.models import Coupon
        cache.clear()
        make_frame('F4-4', price='20.00')
        Coupon.objects.create(code='HALF', online=True, order_discount_type='Percentage',
                              order_discount_amount=Decimal('50'))
        u = make_user('f4f')
        c = client(None)
        c.force_login(u)
        pid = c.post(CREATE, payload('F4-4'), format='json').data['id']
        u.refresh_from_db()
        u.shopping_cart.eyeglasses_set.add(pid)
        self.assertEqual(CompleteSet.objects.get(pk=pid).sub_total, Decimal('20.00'))
        ProductInstance.objects.filter(sku='F4-4').update(price=Decimal('40.00'))
        cart = c.get(f'/api/user/get_user_shopping_cart/{u.shopping_cart.id}').data
        self.assertEqual(Decimal(str(cart['eyeglasses_set'][0]['sub_total'])), Decimal('40.00'))
        res = c.post('/api/order/validate_coupon', {'code': 'HALF', 'complete_set_ids': [pid]}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(Decimal(res.data['discount_amount']), Decimal('20.00'))
        # the preview only reads: the stored row is untouched
        self.assertEqual(CompleteSet.objects.get(pk=pid).sub_total, Decimal('20.00'))
