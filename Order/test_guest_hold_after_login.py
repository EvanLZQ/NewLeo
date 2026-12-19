"""A guest's unpaid hold stays releasable after the guest signs in.

The storefront releases a hold through /order/cancel_pending/<id> for a signed-in
customer. A hold created as a guest belongs to the browser session (customer is
NULL), so that endpoint answers 404 for it; the session-bound
/order/cancel_pending_guest/<id> must keep working on the now signed-in session.
The frontend (lib/releaseHold.ts) falls back from one to the other.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from Order.models import CompleteSet, OrderInfo
from Order.tests import _address_fields, _frame

User = get_user_model()


class GuestHoldAfterLoginTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        frame = _frame('AF-HOLD-1', Decimal('80.10'))
        self.cs = self.client.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json').data['id']
        self.client.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': self.cs}, format='json')
        res = self.client.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, 
            'complete_set_ids': [self.cs], 'email': 'g@example.com',
            'address_data': _address_fields(), 'shipping_method': 'Priority Shipping',
            'country': 'United States'}, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        self.order_id = res.data['order_id']
        User.objects.create_user(username='member@example.com', email='member@example.com', password='Test-Pass-9182!')
        # sign in on the same browser session, as the customer does
        self.assertTrue(self.client.login(username='member@example.com', password='Test-Pass-9182!'))

    def test_account_endpoint_does_not_own_a_guest_hold(self):
        out = self.client.delete('/api/order/cancel_pending/%d' % self.order_id)
        self.assertEqual(out.status_code, 404)
        self.assertEqual(CompleteSet.objects.get(pk=self.cs).order_id, self.order_id)

    def test_guest_endpoint_still_releases_it_after_sign_in(self):
        out = self.client.delete('/api/order/cancel_pending_guest/%d' % self.order_id)
        self.assertEqual(out.status_code, 204, out.content)
        self.assertEqual(OrderInfo.objects.get(pk=self.order_id).order_status, 'CANCELED')
        self.assertIsNone(CompleteSet.objects.get(pk=self.cs).order_id)
