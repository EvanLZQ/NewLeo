"""Round 2 of the checkout fixes (C03 follow-ups).

* guest create_pending refuses to replace an order whose payment is in flight
* create_pending returns the exact pair ids the order holds
* a shipping-discount coupon: the preview reports the same split the order uses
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


class CartReadNeverCancelsTests(_Base):
    """Round 3: the automatic expiry on cart reads was removed. An aged order
    with no recorded PayPal id may still have a PayPal payment under way (the
    frontend carries on when the attach call fails), so only an explicit
    release (or create_pending's own cleanup; note that cleanup asks PayPal
    only when a PayPal order id was recorded, so it cannot protect an order
    whose attach call failed — a known, documented limit) may cancel."""

    def hold(self, price='60.00'):
        cs = self.item(price)
        res = self.create([cs.id])
        self.assertEqual(res.status_code, 201, res.data)
        return cs, OrderInfo.objects.get(pk=res.data['order_id'])

    def test_aged_hold_without_paypal_id_survives_cart_reads(self):
        cs, order = self.hold()
        OrderInfo.objects.filter(pk=order.pk).update(created_at=OLD)   # attach "failed"
        self.client.get('/api/user/get_user_shopping_cart/%d' % self.user.shopping_cart.pk)
        order.refresh_from_db()
        self.assertNotEqual(order.order_status, 'CANCELED')
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, order.pk)

    def test_aged_guest_hold_survives_guest_cart_reads(self):
        guest = APIClient()
        guest.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        frame = _frame('R3-G-%s' % self.id()[-10:], Decimal('80.10'))
        cs = guest.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json').data['id']
        guest.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': cs}, format='json')
        res = guest.post('/api/order/create_pending_guest', {
            'complete_set_ids': [cs], 'email': 'g@example.com',
            'address_data': _address_fields(), 'shipping_method': 'Priority Shipping',
            'country': 'United States'}, format='json')
        OrderInfo.objects.filter(pk=res.data['order_id']).update(created_at=OLD)
        guest.post('/api/order/guest_cart', {'action': 'get'}, format='json')
        self.assertEqual(CompleteSet.objects.get(pk=cs).order_id, res.data['order_id'])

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

    def test_cancel_orders_leaves_needs_review_and_canceled_orders_alone(self):
        cs, order = self.hold()
        OrderInfo.objects.filter(pk=order.pk).update(needs_review=True)
        held = order_views._cancel_orders(OrderInfo.objects.filter(pk=order.pk))
        self.assertEqual(held, [order.pk])
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, order.pk)
        # an order someone else already cancelled is neither held nor touched again
        OrderInfo.objects.filter(pk=order.pk).update(needs_review=False, order_status='CANCELED')
        with mock.patch.object(order_views.CompleteSet.objects, 'filter') as touched:
            held = order_views._cancel_orders(OrderInfo.objects.filter(pk=order.pk))
        self.assertEqual(held, [])
        touched.assert_not_called()


class RefusalRollsCleanupBackTests(_Base):
    def test_authenticated_409_keeps_the_cancelable_order(self):
        a = self.item('60.00')
        first = self.create([a.id])
        self.assertEqual(first.status_code, 201, first.data)
        order_a = OrderInfo.objects.get(pk=first.data['order_id'])
        b = self.item('70.00')
        second_order = self.create([b.id])
        order_b = OrderInfo.objects.get(pk=second_order.data['order_id'])
        # A is safe to cancel; B has a PayPal payment under way
        OrderInfo.objects.filter(pk=order_b.pk).update(paypal_order_id='PP-B')
        with mock.patch(FETCH, return_value={'status': 'APPROVED'}):
            res = self.create([a.id, b.id])
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data['code'], 'payment_in_progress')
        order_a.refresh_from_db(); order_b.refresh_from_db()
        self.assertNotEqual(order_a.order_status, 'CANCELED')
        self.assertNotEqual(order_b.order_status, 'CANCELED')
        self.assertEqual(CompleteSet.objects.get(pk=a.pk).order_id, order_a.pk)
        self.assertEqual(CompleteSet.objects.get(pk=b.pk).order_id, order_b.pk)

    def test_guest_409_keeps_the_cancelable_order(self):
        g = GuestInFlightTests('test_response_lists_the_exact_pairs')
        g.setUp()
        a = g.item()
        first = g.pending(a)
        order_a = OrderInfo.objects.get(pk=first.data['order_id'])
        b = g.item()
        # B sits on a protected order created outside the session pointer
        protected = OrderInfo.objects.create(
            customer=None, email='x@example.com', order_number='ELW-R3-PROT',
            order_status='PROCESSING', payment_status='UNPAID', payment_type='paypal',
            paypal_order_id='PP-B', sub_total=1, shipping_cost=0, total_amount=1,
            address=order_a.address, refound_status='', refound_amount=0, comment='')
        CompleteSet.objects.filter(pk=b).update(order=protected)
        with mock.patch(FETCH, return_value={'status': 'APPROVED'}):
            res = g.pending(a, b)
        self.assertEqual(res.status_code, 409, res.content)
        order_a.refresh_from_db()
        self.assertNotEqual(order_a.order_status, 'CANCELED')
        self.assertEqual(CompleteSet.objects.get(pk=a).order_id, order_a.pk)
        self.assertEqual(CompleteSet.objects.get(pk=b).order_id, protected.pk)
        self.assertEqual(g.client.session['guest_pending_order_id'], order_a.pk)

    def test_guest_previous_order_lookup_ignores_account_orders(self):
        g = GuestInFlightTests('test_response_lists_the_exact_pairs')
        g.setUp()
        a = g.item()
        user = User.objects.create_user(username='acct@example.com', password='pw')
        acct_order = OrderInfo.objects.create(
            customer=user, email='acct@example.com', order_number='ELW-R3-ACCT',
            order_status='PROCESSING', payment_status='UNPAID', payment_type='paypal',
            sub_total=1, shipping_cost=0, total_amount=1, refound_status='',
            refound_amount=0, comment='')
        s = g.client.session
        s['guest_pending_order_id'] = acct_order.pk      # must never be cancelled by a guest
        s.save()
        res = g.pending(a)
        self.assertEqual(res.status_code, 201, res.content)
        acct_order.refresh_from_db()
        self.assertNotEqual(acct_order.order_status, 'CANCELED')


class OneCleanupPassTests(_Base):
    def test_item_and_stale_order_cleanup_run_as_one_locking_pass(self):
        a = self.item('60.00')
        first = self.create([a.id])
        stale = OrderInfo.objects.get(pk=first.data['order_id'])
        OrderInfo.objects.filter(pk=stale.pk).update(created_at=OLD)
        b = self.item('70.00')
        real = order_views._cancel_orders
        with mock.patch.object(order_views, '_cancel_orders', wraps=real) as spy:
            res = self.create([b.id])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(spy.call_count, 1)       # one pass: PayPal first, then locks once in pk order
        stale.refresh_from_db()
        self.assertEqual(stale.order_status, 'CANCELED')


class PricingSettingsReadTests(TestCase):
    def test_load_does_not_create_the_row(self):
        from lens_workflow.models import LensPricingSettings
        LensPricingSettings.objects.all().delete()
        s = LensPricingSettings.load()
        self.assertIsNotNone(s)
        self.assertEqual(LensPricingSettings.objects.count(), 0)


def _order_row(customer, number, **kw):
    base = dict(customer=customer, email='x@example.com', order_number=number,
                order_status='PROCESSING', payment_status='UNPAID', payment_type='paypal',
                sub_total=1, shipping_cost=0, total_amount=1, refound_status='',
                refound_amount=0, comment='')
    base.update(kw)
    return OrderInfo.objects.create(**base)


class CleanupOwnershipTests(_Base):
    """Round 4: checkout cleanup only releases orders the requester may release."""

    def other_account_order(self, cs):
        other = User.objects.create_user(username='other@example.com', password='pw')
        order = _order_row(other, 'ELW-R4-OTHER')
        CompleteSet.objects.filter(pk=cs.pk).update(order=order)
        return other, order

    def test_pair_in_my_cart_on_another_accounts_order_is_not_released(self):
        mine = self.item('60.00')
        theirs = self.item('70.00')
        _, order = self.other_account_order(theirs)
        res = self.create([mine.id, theirs.id])
        self.assertIn(res.status_code, (400, 409), res.data)
        order.refresh_from_db()
        self.assertNotEqual(order.order_status, 'CANCELED')
        self.assertEqual(CompleteSet.objects.get(pk=theirs.pk).order_id, order.pk)
        self.assertIsNone(CompleteSet.objects.get(pk=mine.pk).order_id)   # refusal rolled back

    def test_guest_hold_carried_into_my_cart_is_still_released(self):
        cs = self.item('60.00')
        guest_order = _order_row(None, 'ELW-R4-GUEST')
        CompleteSet.objects.filter(pk=cs.pk).update(order=guest_order)
        res = self.create([cs.id])
        self.assertEqual(res.status_code, 201, res.data)
        guest_order.refresh_from_db()
        self.assertEqual(guest_order.order_status, 'CANCELED')

    def test_owner_changing_before_the_lock_leaves_the_order_alone(self):
        cs = self.item('60.00')
        guest_order = _order_row(None, 'ELW-R4-FLIP')
        CompleteSet.objects.filter(pk=cs.pk).update(order=guest_order)
        acct = User.objects.create_user(username='flip@example.com', password='pw')
        real = order_views.payments.payment_in_flight

        def flip_then_judge(order):
            OrderInfo.objects.filter(pk=order.pk).update(customer=acct)   # createFromGuest wins the race
            return real(order)

        with mock.patch.object(order_views.payments, 'payment_in_flight', side_effect=flip_then_judge):
            held = order_views._cancel_orders(
                OrderInfo.objects.filter(pk=guest_order.pk), allowed_customers={None})
        self.assertEqual(held, [guest_order.pk])
        guest_order.refresh_from_db()
        self.assertNotEqual(guest_order.order_status, 'CANCELED')
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, guest_order.pk)

    def test_unrelated_held_order_does_not_turn_a_400_into_a_409(self):
        held_cs = self.item('60.00')
        held_order = self.create([held_cs.id])
        order = OrderInfo.objects.get(pk=held_order.data['order_id'])
        OrderInfo.objects.filter(pk=order.pk).update(paypal_order_id='PP-HELD', created_at=OLD)
        saved = self.item('70.00')
        CompleteSet.objects.filter(pk=saved.pk).update(saved_for_later=True)
        with mock.patch(FETCH, return_value={'status': 'APPROVED'}):
            res = self.create([saved.id])          # the 30-minute sweep holds the old order
        self.assertEqual(res.status_code, 400, res.data)
        order.refresh_from_db()
        self.assertNotEqual(order.order_status, 'CANCELED')


class GuestWebhookFirstTests(TestCase):
    def test_first_tab_can_still_confirm_after_a_second_checkout(self):
        g = GuestInFlightTests('test_response_lists_the_exact_pairs')
        g.setUp()
        a = g.item()
        first = g.pending(a)
        order_a = OrderInfo.objects.get(pk=first.data['order_id'])
        OrderInfo.objects.filter(pk=order_a.pk).update(paypal_order_id='PP-WH')
        # the webhook settles the payment before the browser confirms
        with mock.patch(FETCH, return_value=paypal_order(
                first.data['total_amount'], custom_id=first.data['order_number'])):
            result = order_views.payments.settle_order_payment(
                {'pk': order_a.pk, 'customer': None}, 'PP-WH', source='webhook')
        self.assertIn(result.outcome, ('paid', 'already_paid'))
        order_a.refresh_from_db()
        self.assertEqual(order_a.payment_status, 'PAID')
        # a second checkout in another tab replaces the pending pointer
        b = g.item()
        second = g.pending(b)
        self.assertEqual(second.status_code, 201, second.content)
        self.assertNotEqual(g.client.session['guest_pending_order_id'], order_a.pk)
        # the first tab now confirms its (already paid) order
        with mock.patch(FETCH, return_value=paypal_order(
                first.data['total_amount'], custom_id=first.data['order_number'])):
            done = g.client.post('/api/order/confirm_payment_guest', {
                'order_id': order_a.pk, 'paypal_order_id': 'PP-WH'}, format='json')
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(done.data['order_number'], order_a.order_number)
        # the second order's own pointer is untouched
        self.assertEqual(g.client.session['guest_pending_order_id'], second.data['order_id'])

    def test_a_stranger_order_id_is_still_refused(self):
        g = GuestInFlightTests('test_response_lists_the_exact_pairs')
        g.setUp()
        g.pending(g.item())
        other = _order_row(None, 'ELW-R4-STRANGER', payment_status='PAID')
        done = g.client.post('/api/order/confirm_payment_guest', {
            'order_id': other.pk, 'paypal_order_id': 'PP-X'}, format='json')
        self.assertEqual(done.status_code, 404)
