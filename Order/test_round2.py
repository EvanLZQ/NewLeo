"""Round 2 of the checkout fixes (C03 follow-ups).

* guest create_pending refuses to replace an order whose payment is in flight
* create_pending returns the exact pair ids the order holds
* a shipping-discount coupon: the preview reports the same split the order uses
* a visitor's own stale unpaid hold is released when the cart is read
* _cancel_orders rechecks under a row lock
* LensPricingSettings.load() never writes
"""
import datetime
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from General.models import Address, Coupon
from Order import views as order_views
from Order.models import CompleteSet, OrderInfo, OrderPayment
from Order.test_audit_fixes import FETCH, paypal_order
from Order.test_checkout_quote import _Base
from Order.tests import _address_fields, _frame

User = get_user_model()
OLD = timezone.now() - datetime.timedelta(minutes=45)


class GuestInFlightTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        self.n = 0

    def item(self):
        self.n += 1
        frame = _frame('R2-%s-%d' % (self.id()[-12:], self.n), Decimal('80.10'))
        cs = self.client.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json').data['id']
        self.client.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': cs}, format='json')
        return cs

    def pending(self, *ids):
        return self.client.post('/api/order/create_pending_guest', {
            'complete_set_ids': list(ids), 'email': 'g@example.com',
            'address_data': _address_fields(), 'shipping_method': 'Priority Shipping',
            'country': 'United States'}, format='json')

    def test_response_lists_the_exact_pairs(self):
        a = self.item()
        res = self.pending(a)
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.data['complete_set_ids'], [a])

    def test_second_checkout_is_refused_while_the_first_is_paying(self):
        a = self.item()
        first = self.pending(a)
        order_a = OrderInfo.objects.get(pk=first.data['order_id'])
        OrderInfo.objects.filter(pk=order_a.pk).update(paypal_order_id='PP-INFLIGHT')
        b = self.item()
        with mock.patch(FETCH, return_value={'status': 'APPROVED'}):
            second = self.pending(b)
        self.assertEqual(second.status_code, 409, second.content)
        self.assertEqual(second.data['code'], 'payment_in_progress')
        self.assertEqual(self.client.session['guest_pending_order_id'], order_a.pk)
        self.assertIsNone(CompleteSet.objects.get(pk=b).order_id)      # B stays in the cart
        self.assertEqual(OrderInfo.objects.filter(customer__isnull=True).count(), 1)
        # the first order can still be confirmed
        with mock.patch(FETCH, return_value=paypal_order(
                first.data['total_amount'], custom_id=first.data['order_number'])):
            done = self.client.post('/api/order/confirm_payment_guest', {
                'order_id': order_a.pk, 'paypal_order_id': 'PP-INFLIGHT'}, format='json')
        self.assertEqual(done.status_code, 200, done.content)
        order_a.refresh_from_db()
        self.assertEqual(order_a.payment_status, 'PAID')


class ShippingCouponSplitTests(_Base):
    def test_preview_reports_item_and_shipping_split_equal_to_the_order(self):
        Coupon.objects.create(code='SHIP100', online=True,
                              shipping_discount_type='Percentage',
                              shipping_discount_amount=Decimal('100'),
                              order_discount_type='Amount', order_discount_amount=Decimal('5'))
        cs = self.item('50.00')
        prev = self.preview([cs.id], 'SHIP100')
        self.assertEqual(prev.status_code, 200, prev.data)
        order = self.create([cs.id], 'SHIP100')
        self.assertEqual(order.status_code, 201, order.data)
        self.assertEqual(prev.data['item_discount'], '5.00')
        self.assertEqual(prev.data['discount_amount'], prev.data['item_discount'])   # compat
        self.assertGreater(Decimal(prev.data['shipping_discount']), 0)
        self.assertEqual(
            Decimal(prev.data['total_coupon_saving']),
            Decimal(prev.data['item_discount']) + Decimal(prev.data['shipping_discount']))
        o = OrderInfo.objects.get(pk=order.data['order_id'])
        self.assertEqual(Decimal(prev.data['total_coupon_saving']), o.discount)


def _release(*a):
    from Order.holds import release_stale_holds
    return release_stale_holds(*a)


class StaleHoldTests(_Base):
    def hold(self, price='60.00'):
        cs = self.item(price)
        res = self.create([cs.id])
        self.assertEqual(res.status_code, 201, res.data)
        return cs, OrderInfo.objects.get(pk=res.data['order_id'])

    def age(self, order):
        OrderInfo.objects.filter(pk=order.pk).update(created_at=OLD)

    def read_cart(self):
        return self.client.get('/api/user/get_user_shopping_cart/%d' % self.user.shopping_cart.pk)

    def test_expired_own_hold_is_released_when_the_cart_is_read(self):
        cs, order = self.hold()
        self.age(order)
        self.assertEqual(self.read_cart().status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.order_status, 'CANCELED')
        self.assertIsNone(CompleteSet.objects.get(pk=cs.pk).order_id)

    def test_fresh_hold_is_kept(self):
        cs, order = self.hold()
        self.read_cart()
        order.refresh_from_db()
        self.assertNotEqual(order.order_status, 'CANCELED')
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, order.pk)

    def test_hold_with_a_paypal_id_is_kept(self):
        cs, order = self.hold()
        OrderInfo.objects.filter(pk=order.pk).update(created_at=OLD, paypal_order_id='PP-1')
        self.read_cart()
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, order.pk)

    def test_hold_with_a_recorded_payment_is_kept(self):
        cs, order = self.hold()
        self.age(order)
        OrderPayment.objects.create(order=order, transaction_id='CAP-R2',
                                    transaction_amount=Decimal('1.00'))
        self.assertEqual(_release(self.user, None), [])
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, order.pk)

    def test_another_customers_hold_is_untouched(self):
        cs, order = self.hold()
        self.age(order)
        other = User.objects.create_user(username='other@example.com', password='pw')
        self.assertEqual(_release(other, None), [])
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, order.pk)

    def test_guest_session_hold_expires_on_guest_cart_read(self):
        guest = APIClient()
        guest.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        frame = _frame('R2-G-%s' % self.id()[-10:], Decimal('80.10'))
        cs = guest.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json').data['id']
        guest.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': cs}, format='json')
        res = guest.post('/api/order/create_pending_guest', {
            'complete_set_ids': [cs], 'email': 'g@example.com',
            'address_data': _address_fields(), 'shipping_method': 'Priority Shipping',
            'country': 'United States'}, format='json')
        OrderInfo.objects.filter(pk=res.data['order_id']).update(created_at=OLD)
        guest.post('/api/order/guest_cart', {'action': 'get'}, format='json')
        self.assertIsNone(CompleteSet.objects.get(pk=cs).order_id)

    def test_cancel_orders_treats_a_paypal_id_attached_after_the_decision_as_held(self):
        cs, order = self.hold()
        real = order_views.payments.payment_in_flight

        def attach_then_judge(o):
            out = real(o)      # judged "not in flight" ...
            OrderInfo.objects.filter(pk=o.pk).update(paypal_order_id='PP-LATE')   # ... then it changes
            return out

        with mock.patch.object(order_views.payments, 'payment_in_flight', attach_then_judge):
            held = order_views._cancel_orders(OrderInfo.objects.filter(pk=order.pk))
        self.assertEqual(held, [order.pk])
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, order.pk)
        order.refresh_from_db()
        self.assertNotEqual(order.order_status, 'CANCELED')


class PricingSettingsReadTests(TestCase):
    def test_load_does_not_create_the_row(self):
        from lens_workflow.models import LensPricingSettings
        LensPricingSettings.objects.all().delete()
        s = LensPricingSettings.load()
        self.assertIsNotNone(s)
        self.assertEqual(LensPricingSettings.objects.count(), 0)
