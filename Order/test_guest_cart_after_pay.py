"""C02: a guest who pays keeps the pairs that were not paid for.

Saved-for-later pairs, and pairs added in another tab while the payment was
open, live in the guest cart. Paying removes only the paid pairs; the session
must still point at that cart afterwards.
"""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from Order.models import CompleteSet, OrderInfo
from Order.test_audit_fixes import FETCH, paypal_order
from Order.tests import _address_fields, _frame

User = get_user_model()
PASSWORD = 'Zx9!qwerty-pass'


class GuestCartAfterPayTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        self._n = 0

    def guest_item(self, price='80.10', saved=False):
        self._n += 1
        frame = _frame('GC-%s-%d' % (self.id()[-14:], self._n), Decimal(price))
        created = self.client.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        cs_id = created.data['id']
        self.client.post('/api/order/guest_cart',
                         {'action': 'add', 'complete_set_id': cs_id}, format='json')
        if saved:
            CompleteSet.objects.filter(pk=cs_id).update(saved_for_later=True)
        return cs_id

    def pending(self, *ids):
        res = self.client.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, 
            'complete_set_ids': list(ids), 'email': 'g@example.com',
            'address_data': _address_fields(), 'shipping_method': 'Priority Shipping',
            'country': 'United States'}, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        return res

    def confirm(self, res, paypal_id='PP-GC-1'):
        with mock.patch(FETCH, return_value=paypal_order(
                res.data['total_amount'], custom_id=res.data['order_number'])):
            return self.client.post('/api/order/confirm_payment_guest', {
                'order_id': res.data['order_id'], 'paypal_order_id': paypal_id},
                format='json')

    def cart_ids(self):
        out = self.client.post('/api/order/guest_cart', {'action': 'get'}, format='json')
        return sorted(i['id'] for i in out.data['eyeglasses_set'])

    def test_saved_for_later_pair_stays_in_the_guest_cart_after_paying(self):
        paid = self.guest_item()
        saved = self.guest_item('95.00', saved=True)
        done = self.confirm(self.pending(paid))
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(self.cart_ids(), [saved])
        # still owned by the session: it can be edited / released
        self.assertEqual(self.client.session.get('guest_cart_id') is not None, True)
        got = self.client.get('/api/order/completeset/%d' % saved)
        self.assertEqual(got.status_code, 200, got.content)

    def test_pair_added_while_paying_stays_in_the_guest_cart(self):
        paid = self.guest_item()
        res = self.pending(paid)
        late = self.guest_item('70.00')          # "another tab" adds C during payment
        self.assertEqual(self.confirm(res).status_code, 200)
        self.assertEqual(self.cart_ids(), [late])

    def test_paid_pair_is_gone_and_empty_cart_pointer_is_kept(self):
        paid = self.guest_item()
        self.assertEqual(self.confirm(self.pending(paid)).status_code, 200)
        # kept even when empty: a pair added while the confirmation ran stays reachable
        self.assertIn('guest_cart_id', self.client.session)
        self.assertNotIn('guest_pending_order_id', self.client.session)
        self.assertEqual(self.cart_ids(), [])

    def test_webhook_first_confirmation_leaves_the_cart_alone(self):
        from Order import payments
        paid = self.guest_item()
        saved = self.guest_item('95.00', saved=True)
        res = self.pending(paid)
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        with mock.patch(FETCH, return_value=paypal_order(
                res.data['total_amount'], custom_id=order.order_number)):
            settled = payments.settle_order_payment(
                {'pk': order.pk}, 'PP-GC-W', require_binding=True, source='webhook')
        self.assertEqual(settled.outcome, 'paid')
        payments.finalize_paid_order(settled.order)
        # the browser's own confirmation arrives later: already paid, no harm
        again = self.confirm(res, paypal_id='PP-GC-W')
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(self.cart_ids(), [saved])

    def test_signing_in_after_paying_merges_the_remaining_pairs(self):
        paid = self.guest_item()
        saved = self.guest_item('95.00', saved=True)
        self.assertEqual(self.confirm(self.pending(paid)).status_code, 200)
        user = User.objects.create_user(username='later@example.com', password=PASSWORD)
        login = self.client.post('/api/user/login', {
            'username': 'later@example.com', 'password': PASSWORD}, format='json')
        self.assertEqual(login.status_code, 200, login.content)
        cart = self.client.post('/api/user/create_shopping_cart', {}, format='json')
        self.assertIn(cart.status_code, (200, 201))
        self.assertEqual([i['id'] for i in cart.data['eyeglasses_set']], [saved])
        user.refresh_from_db()
        self.assertEqual(
            list(user.shopping_cart.eyeglasses_set.values_list('id', flat=True)), [saved])
