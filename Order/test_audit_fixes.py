"""Regression tests for the 2026-12-11 audit batch (P0-1/2, P1-1/2).

Money / order integrity:
  * a paid-for order is never silently lost (cancelled, item-less, changed total)
  * a placed order's items cannot be edited or deleted
  * the shipping country comes from the address (US / Canada only)
  * a PayPal capture must be COMPLETED and bound to our order
"""
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from General.models import Address
from lens_workflow.models import LensIndexOption, LensType
from Order.models import CompleteSet, OrderInfo, OrderPayment
from Order.payments import inspect_paypal_order, _verify_and_extract_capture
from Order.service.order_service import normalize_country
from Order.tests import _address_fields, _frame

User = get_user_model()
FETCH = 'Order.payments._fetch_paypal_order'


def paypal_order(value, *, custom_id=None, invoice_id=None, status='COMPLETED',
                 capture_status='COMPLETED', capture_id='CAP-1', currency='USD',
                 merchant_id=None, extra_captures=()):
    unit = {'amount': {'value': value, 'currency_code': currency},
            'payments': {'captures': [{
                'id': capture_id, 'status': capture_status,
                'amount': {'value': value, 'currency_code': currency}}, *extra_captures]}}
    if custom_id:
        unit['custom_id'] = custom_id
    if invoice_id:
        unit['invoice_id'] = invoice_id
    if merchant_id:
        unit['payee'] = {'merchant_id': merchant_id}
    return {'status': status, 'payer': {'email_address': 'payer@example.com'},
            'purchase_units': [unit]}


class _Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='buyer@example.com', password='test-pass-123')
        self.user.refresh_from_db()
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        self.client.force_login(self.user)
        self.address = Address.objects.create(customer=self.user, **_address_fields())
        self._n = 0

    def set_attached(self, res, paypal_id='PP-ORDER-1'):
        """Simulate a verified attach (that flow is tested in test_paypal_attempts)."""
        OrderInfo.objects.filter(pk=res.data['order_id']).update(paypal_order_id=paypal_id)

    def item(self, price='80.10', owner=None):
        self._n += 1
        cs = CompleteSet.objects.create(frame=_frame('AF-%s-%d' % (self.id()[-12:], self._n),
                                                     Decimal(price)))
        (owner or self.user).shopping_cart.eyeglasses_set.add(cs)
        return cs

    def pending(self, *items, **extra):
        body = {'complete_set_ids': [i.id for i in items], 'address_id': self.address.id,
                'shipping_method': 'Priority Shipping', 'country': 'United States',
                'paypal_checkout_version': 2}
        body.update(extra)
        return self.client.post('/api/order/create_pending', body, format='json')

    def confirm(self, res, paypal_id='PP-ORDER-1', client=None, **po):
        po.setdefault('custom_id', res.data['order_number'])
        with mock.patch(FETCH, return_value=paypal_order(res.data['total_amount'], **po)):
            return (client or self.client).post('/api/order/confirm_payment', {
                'order_id': res.data['order_id'], 'paypal_order_id': paypal_id}, format='json')

    def paid_order(self, price='80.10'):
        cs = self.item(price)
        res = self.pending(cs)
        self.assertEqual(res.status_code, 201, res.data)
        done = self.confirm(res)
        self.assertEqual(done.status_code, 200, done.data)
        return cs, OrderInfo.objects.get(pk=res.data['order_id'])


# ── P0-1: a paid order is never lost ─────────────────────────────────────────

class PaidOrderIsNeverLostTests(_Base):
    def test_happy_path_still_pays_and_emails(self):
        cs = self.item()
        res = self.pending(cs)
        done = self.confirm(res)
        self.assertEqual(done.status_code, 200, done.data)
        self.assertTrue(done.data['success'])
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertFalse(order.needs_review)
        self.assertEqual(order.paypal_order_id, 'PP-ORDER-1')
        self.assertEqual(CompleteSet.objects.filter(order=order).count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        payment = OrderPayment.objects.get(order=order)
        self.assertEqual(payment.transaction_status, 'completed')
        self.assertTrue(payment.payment_response['bound_to_order'])

    def test_cancelled_order_that_gets_paid_is_recorded_and_flagged_not_paid(self):
        # The audit repro: pending -> cancel_pending (204) -> confirm with a
        # real capture used to give PAID + CANCELED + 0 items.
        cs = self.item()
        res = self.pending(cs)
        self.assertEqual(
            self.client.delete('/api/order/cancel_pending/%d' % res.data['order_id']).status_code, 204)
        done = self.confirm(res)
        self.assertEqual(done.status_code, 202, done.data)
        self.assertFalse(done.data['success'])
        self.assertTrue(done.data['payment_received'])
        self.assertIn(res.data['order_number'], done.data['error'])
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertEqual(order.payment_status, 'PROCESSING')       # not PAID
        self.assertTrue(order.needs_review)
        self.assertIn('cancelled', order.review_note)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)   # money trail
        self.assertEqual(len(mail.outbox), 0)                                   # no "order placed" mail
        # A retry of the same confirm answers the same way, creates nothing new.
        again = self.confirm(res)
        self.assertEqual(again.status_code, 202)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)

    def test_review_is_logged_at_error_level(self):
        res = self.pending(self.item())
        self.client.delete('/api/order/cancel_pending/%d' % res.data['order_id'])
        with self.assertLogs('Order.payments', level='ERROR') as logs:
            self.confirm(res)
        self.assertIn('PAYMENT NEEDS REVIEW', logs.output[0])

    def test_confirm_twice_is_idempotent(self):
        res = self.pending(self.item())
        first = self.confirm(res)
        second = self.confirm(res)     # double click / retry after a lost response
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(second.data['order_number'], res.data['order_number'])
        self.assertEqual(OrderPayment.objects.filter(order_id=res.data['order_id']).count(), 1)
        self.assertEqual(len(mail.outbox), 1)      # not mailed twice

    def test_paid_order_rejects_a_different_payment(self):
        _, order = self.paid_order()
        with mock.patch(FETCH, return_value=paypal_order('92.12', custom_id=order.order_number,
                                                         capture_id='CAP-2')):
            res = self.client.post('/api/order/confirm_payment', {
                'order_id': order.pk, 'paypal_order_id': 'PP-OTHER-9'}, format='json')
        # A second verified capture for a PAID order is recorded and flagged,
        # never re-paid and never silently dropped.
        self.assertEqual(res.status_code, 202)
        self.assertTrue(res.data['duplicate_payment'])
        order.refresh_from_db()
        self.assertEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)

    def test_same_paypal_payment_cannot_settle_two_orders(self):
        _, order = self.paid_order()
        res2 = self.pending(self.item())
        with mock.patch(FETCH, return_value=paypal_order(res2.data['total_amount'],
                                                         custom_id=res2.data['order_number'])):
            res = self.client.post('/api/order/confirm_payment', {
                'order_id': res2.data['order_id'], 'paypal_order_id': 'PP-ORDER-1'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['error'], 'This PayPal payment has already been used')

    def test_another_customers_order_is_404(self):
        res = self.pending(self.item())
        other = APIClient()
        other.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        stranger = User.objects.create_user(username='x@example.com', password='test-pass-123')
        other.force_login(stranger)
        self.assertEqual(self.confirm(res, client=other).status_code, 404)

    def test_confirm_when_paypal_cannot_be_reached_is_a_retryable_400(self):
        res = self.pending(self.item())
        with mock.patch(FETCH, return_value=None):
            out = self.client.post('/api/order/confirm_payment', {
                'order_id': res.data['order_id'], 'paypal_order_id': 'PP-ORDER-1'}, format='json')
        self.assertEqual(out.status_code, 400)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')


class CancelGuardTests(_Base):
    def attach(self, res, paypal_id='PP-ORDER-1'):
        # The real protocol: register the attempt, then a server-verified attach.
        import uuid
        attempt = str(uuid.uuid4())
        began = self.client.post('/api/order/begin_paypal_attempt', {
            'order_id': res.data['order_id'], 'attempt_id': attempt}, format='json')
        if began.status_code != 200:
            return began
        created = {'id': paypal_id, 'status': 'CREATED', 'purchase_units': [{
            'custom_id': res.data['order_number'], 'invoice_id': res.data['order_number'],
            'amount': {'value': res.data['total_amount'], 'currency_code': 'USD'}}]}
        with mock.patch(FETCH, return_value=created):
            return self.client.post('/api/order/attach_paypal_order', {
                'order_id': res.data['order_id'], 'attempt_id': attempt,
                'paypal_order_id': paypal_id}, format='json')

    def test_attach_records_the_paypal_order(self):
        res = self.pending(self.item())
        self.assertEqual(self.attach(res).status_code, 200)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).paypal_order_id, 'PP-ORDER-1')

    def test_attach_refuses_a_dead_checkout(self):
        res = self.pending(self.item())
        self.client.delete('/api/order/cancel_pending/%d' % res.data['order_id'])
        out = self.attach(res)
        self.assertEqual(out.status_code, 409)
        self.assertEqual(out.data['code'], 'order_not_payable')

    def test_attach_validates_input_and_ownership(self):
        res = self.pending(self.item())
        self.assertEqual(self.attach(res, '../../x').status_code, 400)
        other = APIClient()
        other.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        other.force_login(User.objects.create_user(username='y@example.com', password='test-pass-123'))
        self.assertEqual(other.post('/api/order/attach_paypal_order', {
            'order_id': res.data['order_id'], 'paypal_order_id': 'PP-ORDER-1'},
            format='json').status_code, 404)

    def test_back_button_cancel_still_works_without_a_paypal_order(self):
        res = self.pending(self.item())
        out = self.client.delete('/api/order/cancel_pending/%d' % res.data['order_id'])
        self.assertEqual(out.status_code, 204)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).order_status, 'CANCELED')

    def test_cancel_is_refused_when_the_paypal_popup_was_opened_but_not_approved(self):
        # Hardening: a CREATED PayPal order can be approved in another window at
        # any moment, so it no longer authorises a release.
        res = self.pending(self.item())
        self.attach(res)
        with mock.patch(FETCH, return_value={'status': 'CREATED'}):
            out = self.client.delete('/api/order/cancel_pending/%d' % res.data['order_id'])
        self.assertEqual(out.status_code, 409)

    def test_cancel_is_refused_once_paypal_has_the_money(self):
        cs = self.item()
        res = self.pending(cs)
        self.attach(res)
        for state in ('COMPLETED', 'APPROVED'):
            with mock.patch(FETCH, return_value={'status': state}):
                out = self.client.delete('/api/order/cancel_pending/%d' % res.data['order_id'])
            self.assertEqual(out.status_code, 409, state)
            self.assertEqual(out.data['code'], 'payment_in_progress')
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertEqual(order.order_status, 'PROCESSING')
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, order.pk)

    def test_cancel_fails_closed_when_paypal_is_unreachable(self):
        res = self.pending(self.item())
        self.attach(res)
        with mock.patch(FETCH, return_value=None):
            out = self.client.delete('/api/order/cancel_pending/%d' % res.data['order_id'])
        self.assertEqual(out.status_code, 409)

    def test_cancel_of_a_paid_order_is_refused(self):
        _, order = self.paid_order()
        out = self.client.delete('/api/order/cancel_pending/%d' % order.pk)
        self.assertEqual(out.status_code, 404)
        self.assertEqual(OrderInfo.objects.get(pk=order.pk).payment_status, 'PAID')

    def test_a_new_checkout_does_not_cancel_an_order_with_a_captured_payment(self):
        cs = self.item()
        res = self.pending(cs)
        self.attach(res)
        with mock.patch(FETCH, return_value={'status': 'COMPLETED'}):
            again = self.pending(cs)       # e.g. a second tab starts checkout
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.data['code'], 'payment_in_progress')
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).order_status, 'PROCESSING')
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, res.data['order_id'])

    def test_a_new_checkout_still_replaces_an_abandoned_one(self):
        cs = self.item()
        first = self.pending(cs)
        second = self.pending(cs)          # old behaviour: step 0a cancels the first
        self.assertEqual(second.status_code, 201)
        self.assertEqual(OrderInfo.objects.get(pk=first.data['order_id']).order_status, 'CANCELED')


class GuestPaymentTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        frame = _frame('AF-GUEST-1', Decimal('80.10'))
        created = self.client.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json')
        self.cs = created.data['id']
        self.client.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': self.cs},
                         format='json')
        self.res = self.client.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, 
            'complete_set_ids': [self.cs], 'email': 'g@example.com',
            'address_data': _address_fields(), 'shipping_method': 'Priority Shipping',
            'country': 'United States'}, format='json')
        self.assertEqual(self.res.status_code, 201, self.res.content)

    def confirm(self):
        with mock.patch(FETCH, return_value=paypal_order(
                self.res.data['total_amount'], custom_id=self.res.data['order_number'])):
            return self.client.post('/api/order/confirm_payment_guest', {
                'order_id': self.res.data['order_id'], 'paypal_order_id': 'PP-G-1'}, format='json')

    def test_guest_cancel_then_confirm_is_flagged_not_paid(self):
        oid = self.res.data['order_id']
        self.assertEqual(self.client.delete('/api/order/cancel_pending_guest/%d' % oid).status_code, 204)
        # cancel clears the session pointer; a confirm now cannot even find it,
        # which is why the frontend must never cancel after a capture started.
        self.assertEqual(self.confirm().status_code, 404)

    def test_guest_cancel_is_refused_when_paypal_has_the_money(self):
        oid = self.res.data['order_id']
        OrderInfo.objects.filter(pk=oid).update(paypal_order_id='PP-G-1')
        with mock.patch(FETCH, return_value={'status': 'COMPLETED'}):
            cancel = self.client.delete('/api/order/cancel_pending_guest/%d' % oid)
        self.assertEqual(cancel.status_code, 409)
        self.assertEqual(self.confirm().status_code, 200)

    def test_guest_confirm_then_retry_is_idempotent(self):
        first = self.confirm()
        self.assertEqual(first.status_code, 200, first.content)
        again = self.confirm()
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(again.data['order_number'], self.res.data['order_number'])
        self.assertEqual(OrderPayment.objects.filter(order_id=self.res.data['order_id']).count(), 1)

    def test_guest_attach_needs_the_session(self):
        stranger = APIClient()
        stranger.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        out = stranger.post('/api/order/attach_paypal_order_guest', {
            'order_id': self.res.data['order_id'], 'paypal_order_id': 'PP-G-1'}, format='json')
        self.assertEqual(out.status_code, 404)


# ── P0-2: a placed order's items are frozen, totals are re-derived ──────────

class PlacedOrderItemsAreFrozenTests(_Base):
    def test_paid_item_cannot_be_patched_or_deleted(self):
        cs, order = self.paid_order()
        patch = self.client.patch('/api/order/updatecompleteset/%d' % cs.id,
                                  {'sub_color': 'red'}, format='json')
        self.assertEqual(patch.status_code, 409, patch.data)
        self.assertEqual(patch.data['code'], 'item_on_placed_order')
        delete = self.client.delete('/api/order/deletecompleteset/%d' % cs.id)
        self.assertEqual(delete.status_code, 409)
        self.assertTrue(CompleteSet.objects.filter(pk=cs.pk, order=order).exists())

    def test_item_of_an_order_under_review_is_frozen_too(self):
        cs = self.item()
        res = self.pending(cs)
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        OrderInfo.objects.filter(pk=order.pk).update(payment_status='PROCESSING', needs_review=True)
        self.assertEqual(self.client.delete('/api/order/deletecompleteset/%d' % cs.id).status_code, 409)

    def test_ordinary_cart_edits_still_work(self):
        cs = self.item()
        ok = self.client.patch('/api/order/updatecompleteset/%d' % cs.id,
                               {'saved_for_later': True}, format='json')
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual(self.client.delete('/api/order/deletecompleteset/%d' % cs.id).status_code, 204)

    def test_editing_an_item_of_an_abandoned_checkout_works_and_ends_that_checkout(self):
        # The customer left the payment step (tab closed, no cancel call) and
        # now edits their cart: must not be stuck behind a 409.
        cs = self.item()
        res = self.pending(cs)
        out = self.client.delete('/api/order/deletecompleteset/%d' % cs.id)
        self.assertEqual(out.status_code, 204)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).order_status, 'CANCELED')

    def test_edit_is_refused_when_a_payment_may_be_in_flight(self):
        cs = self.item()
        res = self.pending(cs)
        self.set_attached(res)
        with mock.patch(FETCH, return_value={'status': 'APPROVED'}):
            out = self.client.patch('/api/order/updatecompleteset/%d' % cs.id,
                                    {'saved_for_later': True}, format='json')
        self.assertEqual(out.status_code, 409)
        self.assertEqual(out.data['code'], 'payment_in_progress')
        self.assertFalse(CompleteSet.objects.get(pk=cs.pk).saved_for_later)

    def test_underpay_attack_upgrade_after_pending_is_not_paid_as_normal(self):
        # audit_probes2: cheap lens at checkout, swap to a $300 lens, pay the
        # old total. The swap now ends the checkout, so the payment cannot
        # settle the order as PAID.
        lt = LensType.objects.create(code='SVX', label='SV', is_prescription_required=False)
        cheap = LensIndexOption.objects.create(lens_type=lt, tier='Eco', option_label='1.56',
                                               index_value=Decimal('1.56'), price=Decimal('0'))
        rich = LensIndexOption.objects.create(lens_type=lt, tier='Prem', option_label='1.74',
                                              index_value=Decimal('1.74'), price=Decimal('300'))
        cs = self.item('50.00')
        CompleteSet.objects.filter(pk=cs.pk).update(lens_type=lt, index_option=cheap)
        res = self.pending(cs)
        self.assertEqual(res.status_code, 201, res.data)
        patch = self.client.patch('/api/order/updatecompleteset/%d' % cs.id,
                                  {'index_option': rich.id}, format='json')
        self.assertEqual(patch.status_code, 200, patch.data)
        done = self.confirm(res)
        self.assertEqual(done.status_code, 202, done.data)
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)

    def test_confirm_flags_an_order_whose_total_no_longer_matches_its_items(self):
        # Even if an item is changed behind the API's back, confirm re-derives
        # the total from the items and refuses to call it a normal payment.
        cs = self.item('50.00')
        res = self.pending(cs)
        CompleteSet.objects.filter(pk=cs.pk).update(sub_total=Decimal('350.00'))
        done = self.confirm(res)
        self.assertEqual(done.status_code, 202, done.data)
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertEqual(order.payment_status, 'PROCESSING')
        self.assertIn('total changed', order.review_note)
        self.assertEqual(len(mail.outbox), 0)

    def test_confirm_flags_an_order_that_lost_its_items(self):
        cs = self.item()
        res = self.pending(cs)
        CompleteSet.objects.filter(pk=cs.pk).update(order=None)
        done = self.confirm(res)
        self.assertEqual(done.status_code, 202)
        self.assertIn('no items', OrderInfo.objects.get(pk=res.data['order_id']).review_note)


# ── P1-1: the shipping country comes from the address ───────────────────────

class ShippingCountryTests(_Base):
    def test_normalize_country(self):
        for raw in ('United States', 'US', 'usa', 'U.S.A.', ' united states of america '):
            self.assertEqual(normalize_country(raw), 'United States', raw)
        for raw in ('Canada', 'CA', 'can', 'CANADA'):
            self.assertEqual(normalize_country(raw), 'Canada', raw)
        for raw in ('Germany', 'Mexico', '', None, 'United Kingdom', 'USSR'):
            self.assertIsNone(normalize_country(raw), raw)

    def test_us_address_cannot_dodge_customs_by_posting_canada(self):
        res = self.pending(self.item('100.00'), country='Canada')   # US address
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['customs_fee'], '15.00')
        self.assertEqual(res.data['total_amount'], '115.00')

    def test_us_address_cannot_get_ups(self):
        res = self.pending(self.item('40.00'), country='Canada', shipping_method='UPS')
        self.assertEqual(res.data['shipping_cost'], '8.95')        # Priority, not UPS $24.95
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).shipping_company,
                         'Priority Shipping')

    def test_canadian_address_pays_no_customs_whatever_is_posted(self):
        ca = Address.objects.create(customer=self.user, **_address_fields(
            country='Canada', province_state='Ontario (ON)', post_code='M5V 2T6'))
        self.address = ca
        res = self.pending(self.item('100.00'), country='United States')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['customs_fee'], '0.00')
        self.assertEqual(res.data['total_amount'], '100.00')

    def test_canadian_ups_is_priced_as_ups(self):
        self.address = Address.objects.create(customer=self.user, **_address_fields(country='CA'))
        res = self.pending(self.item('40.00'), shipping_method='UPS')
        self.assertEqual(res.data['shipping_cost'], '24.95')

    def test_us_aliases_are_treated_as_the_united_states(self):
        for alias in ('US', 'USA', 'united states'):
            self.address = Address.objects.create(customer=self.user, **_address_fields(country=alias))
            res = self.pending(self.item('100.00'))
            self.assertEqual(res.status_code, 201, (alias, res.data))
            self.assertEqual(res.data['customs_fee'], '15.00', alias)

    def test_unsupported_country_is_refused_and_nothing_is_created(self):
        cs = self.item()
        self.address = Address.objects.create(customer=self.user, **_address_fields(country='Germany'))
        before = OrderInfo.objects.count()
        res = self.pending(cs, country='Canada')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'unsupported_country')
        self.assertIn('United States and Canada', res.data['error'])
        self.assertEqual(OrderInfo.objects.count(), before)
        self.assertIsNone(CompleteSet.objects.get(pk=cs.pk).order_id)

    def test_refusal_does_not_cancel_the_customers_other_checkout(self):
        cs = self.item()
        first = self.pending(cs)
        self.address = Address.objects.create(customer=self.user, **_address_fields(country='France'))
        self.assertEqual(self.pending(cs).status_code, 400)
        self.assertEqual(OrderInfo.objects.get(pk=first.data['order_id']).order_status, 'PROCESSING')
        self.assertEqual(CompleteSet.objects.get(pk=cs.pk).order_id, first.data['order_id'])

    def test_confirm_uses_the_same_totals_for_a_canadian_order(self):
        self.address = Address.objects.create(customer=self.user, **_address_fields(country='Canada'))
        res = self.pending(self.item('40.00'), shipping_method='UPS')
        done = self.confirm(res)
        self.assertEqual(done.status_code, 200, done.data)

    def test_guest_country_comes_from_the_address(self):
        client = APIClient()
        client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        frame = _frame('AF-GUEST-CTRY', Decimal('100.00'))
        cs = client.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json').data['id']
        client.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': cs}, format='json')

        def go(country_in_address, posted):
            return client.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, 
                'complete_set_ids': [cs], 'email': 'g@example.com',
                'address_data': _address_fields(country=country_in_address),
                'shipping_method': 'Priority Shipping', 'country': posted}, format='json')

        bad = go('Germany', 'Canada')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.data['code'], 'unsupported_country')
        spoof = go('US', 'Canada')
        self.assertEqual(spoof.status_code, 201, spoof.content)
        self.assertEqual(spoof.data['customs_fee'], '15.00')
        order = OrderInfo.objects.get(pk=spoof.data['order_id'])
        self.assertEqual(order.address.country, 'United States')   # stored canonically


# ── P1-2: the capture must be COMPLETED and bound to our order ──────────────

class CaptureVerificationTests(TestCase):
    def check(self, order, total='92.12', number='ELW-1', **kw):
        return inspect_paypal_order(order, Decimal(total), number, **kw)

    def test_pending_capture_is_refused(self):
        result = self.check(paypal_order('92.12', custom_id='ELW-1', capture_status='PENDING'))
        self.assertFalse(result.ok)
        self.assertTrue(result.capture_pending)
        self.assertIn('PENDING', result.error)

    def test_declined_or_missing_status_is_refused(self):
        for status in ('DECLINED', 'REFUNDED', None):
            order = paypal_order('92.12', custom_id='ELW-1', capture_status=status)
            if status is None:
                del order['purchase_units'][0]['payments']['captures'][0]['status']
            self.assertFalse(self.check(order).ok, status)

    def test_bound_payment_passes(self):
        for tag in ({'custom_id': 'ELW-1'}, {'invoice_id': 'ELW-1'},
                    {'custom_id': 'ELW-1', 'invoice_id': 'ELW-1'}):
            result = self.check(paypal_order('92.12', **tag))
            self.assertTrue(result.ok, tag)
            self.assertTrue(result.bound)

    def test_payment_for_another_order_is_refused(self):
        for tag in ({'custom_id': 'ELW-2'}, {'invoice_id': 'ELW-2'},
                    {'custom_id': 'ELW-1', 'invoice_id': 'ELW-2'}):
            result = self.check(paypal_order('92.12', **tag))
            self.assertFalse(result.ok, tag)
            self.assertEqual(result.error, 'PayPal payment belongs to a different order')

    def test_unbound_payment_is_tolerated_only_while_binding_is_not_required(self):
        old_bundle = paypal_order('92.12')
        self.assertTrue(self.check(old_bundle).ok)                          # default: deploy window
        self.assertFalse(self.check(old_bundle).bound)
        strict = self.check(old_bundle, require_binding=True)
        self.assertFalse(strict.ok)
        self.assertEqual(strict.error, 'PayPal payment is not linked to this order')
        with override_settings(PAYPAL_REQUIRE_ORDER_BINDING=True):
            self.assertFalse(self.check(old_bundle).ok)

    def test_multiple_captures_are_summed_and_pending_ones_ignored(self):
        extra = [{'id': 'CAP-2', 'status': 'COMPLETED',
                  'amount': {'value': '50.00', 'currency_code': 'USD'}},
                 {'id': 'CAP-3', 'status': 'PENDING',
                  'amount': {'value': '999.00', 'currency_code': 'USD'}}]
        order = paypal_order('50.00', custom_id='ELW-1', extra_captures=extra)
        # Exact-amount rule: two completed captures are never a normal payment;
        # the verified evidence is kept and the order goes to staff review.
        ok = self.check(order, total='100.00')
        self.assertFalse(ok.ok)
        self.assertTrue(ok.mismatch)
        self.assertEqual(ok.amount, Decimal('100.00'))
        self.assertFalse(self.check(order, total='100.01').ok)

    def test_merchant_pin_is_optional_and_enforced_when_set(self):
        order = paypal_order('92.12', custom_id='ELW-1', merchant_id='MERCHANT-A')
        self.assertTrue(self.check(order).ok)                               # env absent: no check
        with override_settings(PAYPAL_MERCHANT_ID='MERCHANT-A'):
            self.assertTrue(self.check(order).ok)
        with override_settings(PAYPAL_MERCHANT_ID='MERCHANT-B'):
            self.assertFalse(self.check(order).ok)
            self.assertFalse(self.check(paypal_order('92.12', custom_id='ELW-1')).ok)

    def test_order_level_status_must_be_completed(self):
        self.assertFalse(self.check(paypal_order('92.12', custom_id='ELW-1', status='APPROVED')).ok)

    def test_wrapper_keeps_the_old_triple_contract(self):
        with mock.patch(FETCH, return_value=paypal_order('92.12', custom_id='ELW-1')):
            self.assertEqual(_verify_and_extract_capture('PP-X', Decimal('92.12'), 'ELW-1'),
                             ('CAP-1', Decimal('92.12'), 'payer@example.com'))
        with mock.patch(FETCH, return_value=paypal_order('92.12', capture_status='PENDING')):
            self.assertEqual(_verify_and_extract_capture('PP-X', Decimal('92.12'))[0], None)


class ConfirmBindingTests(_Base):
    def test_confirm_refuses_a_payment_made_for_another_order(self):
        res = self.pending(self.item())
        done = self.confirm(res, custom_id='ELW-SOMEONE-ELSE')
        self.assertEqual(done.status_code, 400)
        self.assertEqual(done.data['error'], 'PayPal payment belongs to a different order')
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')
        self.assertFalse(OrderPayment.objects.exists())

    def test_confirm_refuses_a_pending_capture(self):
        res = self.pending(self.item())
        done = self.confirm(res, capture_status='PENDING')
        self.assertEqual(done.status_code, 400)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')

    def test_confirm_accepts_an_old_bundle_payment_with_no_order_tag(self):
        res = self.pending(self.item())
        # An in-flight LEGACY order (created before the attempt protocol).
        OrderInfo.objects.filter(pk=res.data['order_id']).update(paypal_checkout_version=None)
        with mock.patch(FETCH, return_value=paypal_order(res.data['total_amount'])):
            done = self.client.post('/api/order/confirm_payment', {
                'order_id': res.data['order_id'], 'paypal_order_id': 'PP-OLD-1'}, format='json')
        self.assertEqual(done.status_code, 200, done.data)

    def test_confirm_refuses_an_untagged_payment_for_a_v2_order_even_without_the_flag(self):
        res = self.pending(self.item())
        with mock.patch(FETCH, return_value=paypal_order(res.data['total_amount'])):
            done = self.client.post('/api/order/confirm_payment', {
                'order_id': res.data['order_id'], 'paypal_order_id': 'PP-OLD-1'}, format='json')
        self.assertEqual(done.status_code, 400, done.data)
        self.assertFalse(OrderPayment.objects.exists())

    @override_settings(PAYPAL_REQUIRE_ORDER_BINDING=True)
    def test_confirm_refuses_an_untagged_payment_once_binding_is_required(self):
        res = self.pending(self.item())
        with mock.patch(FETCH, return_value=paypal_order(res.data['total_amount'])):
            done = self.client.post('/api/order/confirm_payment', {
                'order_id': res.data['order_id'], 'paypal_order_id': 'PP-OLD-1'}, format='json')
        self.assertEqual(done.status_code, 400)

    def test_client_reported_json_is_size_capped(self):
        res = self.pending(self.item())
        with mock.patch(FETCH, return_value=paypal_order(res.data['total_amount'],
                                                         custom_id=res.data['order_number'])):
            self.client.post('/api/order/confirm_payment', {
                'order_id': res.data['order_id'], 'paypal_order_id': 'PP-ORDER-1',
                'payment_response': {'junk': 'x' * 50000}}, format='json')
        payment = OrderPayment.objects.get(order_id=res.data['order_id'])
        self.assertEqual(payment.payment_response['client_reported'], {'truncated': True})


# ── Webhook ──────────────────────────────────────────────────────────────────

@override_settings(ADMINS=[('t', 'ops@example.com')])
class WebhookTests(_Base):
    URL = '/api/order/paypal_webhook'

    def event(self, res, **overrides):
        body = {'id': 'WH-1', 'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': {
            'custom_id': res.data['order_number'],
            'supplementary_data': {'related_ids': {'order_id': 'PP-ORDER-1'}}}}
        body.update(overrides)
        return body

    def post(self, body):
        return APIClient().post(self.URL, body, format='json')

    def test_disabled_without_webhook_id(self):
        res = self.pending(self.item())
        self.assertEqual(self.post(self.event(res)).status_code, 404)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_bad_signature_is_rejected_and_changes_nothing(self):
        res = self.pending(self.item())
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=False), \
                mock.patch(FETCH) as fetch:
            out = self.post(self.event(res))
        self.assertEqual(out.status_code, 400)
        fetch.assert_not_called()
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_missing_signature_headers_fail_verification(self):
        from Order.webhooks import verify_webhook_signature

        class Req:
            META = {}
        with mock.patch('Order.webhooks.requests.post') as post:
            self.assertFalse(verify_webhook_signature(Req(), {}))
        post.assert_not_called()

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_signature_is_checked_with_paypal_and_webhook_id(self):
        from Order.webhooks import verify_webhook_signature

        class Req:
            META = {'HTTP_PAYPAL_AUTH_ALGO': 'a', 'HTTP_PAYPAL_CERT_URL': 'c',
                    'HTTP_PAYPAL_TRANSMISSION_ID': 'i', 'HTTP_PAYPAL_TRANSMISSION_SIG': 's',
                    'HTTP_PAYPAL_TRANSMISSION_TIME': 't'}
        reply = mock.Mock()
        reply.json.return_value = {'verification_status': 'SUCCESS'}
        with mock.patch('Order.payments._get_paypal_access_token', return_value='tok'), \
                mock.patch('Order.webhooks.requests.post', return_value=reply) as post:
            self.assertTrue(verify_webhook_signature(Req(), {'id': 'e'}))
        sent = post.call_args.kwargs['json']
        self.assertEqual(sent['webhook_id'], 'WH-ID')
        self.assertEqual(sent['webhook_event'], {'id': 'e'})
        self.assertEqual(sent['transmission_sig'], 's')
        reply.json.return_value = {'verification_status': 'FAILURE'}
        with mock.patch('Order.payments._get_paypal_access_token', return_value='tok'), \
                mock.patch('Order.webhooks.requests.post', return_value=reply):
            self.assertFalse(verify_webhook_signature(Req(), {'id': 'e'}))

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_valid_capture_event_settles_an_order_whose_browser_never_confirmed(self):
        res = self.pending(self.item())
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal_order(
                    res.data['total_amount'], custom_id=res.data['order_number'])):
            out = self.post(self.event(res))
            replay = self.post(self.event(res))       # PayPal retries are harmless
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.json()['outcome'], 'paid')
        self.assertEqual(replay.json()['outcome'], 'already_paid')
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_event_for_a_cancelled_order_is_flagged_not_dropped(self):
        res = self.pending(self.item())
        self.client.delete('/api/order/cancel_pending/%d' % res.data['order_id'])
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal_order(
                    res.data['total_amount'], custom_id=res.data['order_number'])):
            out = self.post(self.event(res))
        self.assertEqual(out.json()['outcome'], 'review')
        self.assertTrue(OrderInfo.objects.get(pk=res.data['order_id']).needs_review)

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_unbound_or_other_events_are_ignored(self):
        res = self.pending(self.item())
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True):
            other = self.post({'id': 'x', 'event_type': 'CHECKOUT.ORDER.APPROVED', 'resource': {}})
            unbound = self.post({'id': 'y', 'event_type': 'PAYMENT.CAPTURE.COMPLETED',
                                 'resource': {'supplementary_data': {
                                     'related_ids': {'order_id': 'PP-ORDER-1'}}}})
            unknown = self.post(self.event(res, resource={
                'custom_id': 'ELW-NOPE', 'supplementary_data': {
                    'related_ids': {'order_id': 'PP-ORDER-1'}}}))
        for out in (other, unbound, unknown):
            self.assertEqual(out.status_code, 200)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_webhook_never_settles_a_payment_bound_to_another_order(self):
        res = self.pending(self.item())
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal_order(
                    res.data['total_amount'], custom_id='ELW-OTHER')):
            out = self.post(self.event(res))
        self.assertEqual(out.json()['outcome'], 'rejected')
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_paypal_unreachable_asks_paypal_to_retry(self):
        res = self.pending(self.item())
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=None):
            out = self.post(self.event(res))
        self.assertEqual(out.status_code, 503)

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_get_and_garbage_are_refused(self):
        self.assertEqual(APIClient().get(self.URL).status_code, 405)
        out = APIClient().generic('POST', self.URL, data=b'not json', content_type='application/json')
        self.assertEqual(out.status_code, 400)


# ── Reconcile command ────────────────────────────────────────────────────────

class ReconcileCommandTests(_Base):
    def run_cmd(self, *args, paypal=None, **kw):
        out = StringIO()
        with mock.patch(FETCH, side_effect=paypal or (lambda pid: None)):
            call_command('reconcile_paypal_orders', *args, stdout=out, **kw)
        return out.getvalue()

    def captured_but_unconfirmed(self):
        cs = self.item()
        res = self.pending(cs)
        self.set_attached(res)
        return res

    def test_dry_run_reports_and_changes_nothing(self):
        res = self.captured_but_unconfirmed()
        text = self.run_cmd(paypal=lambda pid: paypal_order(
            res.data['total_amount'], custom_id=res.data['order_number']))
        self.assertIn('CAPTURED-UNPAID', text)
        self.assertIn(res.data['order_number'], text)
        self.assertIn('DRY RUN', text)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')
        self.assertFalse(OrderPayment.objects.exists())

    def test_apply_settles_a_captured_but_unpaid_order(self):
        res = self.captured_but_unconfirmed()
        text = self.run_cmd('--apply', paypal=lambda pid: paypal_order(
            res.data['total_amount'], custom_id=res.data['order_number']))
        self.assertIn('-> paid', text)
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertEqual(len(mail.outbox), 1)
        # running it again is a no-op
        again = self.run_cmd('--apply', paypal=lambda pid: paypal_order(
            res.data['total_amount'], custom_id=res.data['order_number']))
        self.assertNotIn('CAPTURED-UNPAID', again)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)

    def test_apply_flags_a_cancelled_order_instead_of_losing_the_payment(self):
        res = self.pending(self.item())
        self.set_attached(res)
        OrderInfo.objects.filter(pk=res.data['order_id']).update(order_status='CANCELED')
        CompleteSet.objects.filter(order_id=res.data['order_id']).update(order=None)
        text = self.run_cmd('--apply', paypal=lambda pid: paypal_order(
            res.data['total_amount'], custom_id=res.data['order_number']))
        self.assertIn('-> review', text)
        self.assertTrue(OrderInfo.objects.get(pk=res.data['order_id']).needs_review)
        self.assertEqual(OrderPayment.objects.filter(order_id=res.data['order_id']).count(), 1)

    def test_unbound_capture_is_reported_but_never_auto_settled(self):
        res = self.captured_but_unconfirmed()
        text = self.run_cmd('--apply', paypal=lambda pid: paypal_order(res.data['total_amount']))
        self.assertIn('CAPTURED-UNBOUND', text)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')

    def test_pending_capture_uncaptured_and_lookup_failures(self):
        res = self.captured_but_unconfirmed()
        pending = self.run_cmd('--apply', paypal=lambda pid: paypal_order(
            res.data['total_amount'], custom_id=res.data['order_number'], capture_status='PENDING'))
        self.assertIn('CAPTURE-PENDING', pending)
        created = self.run_cmd('--apply', paypal=lambda pid: {'status': 'CREATED'})
        self.assertNotIn('CAPTURED', created)
        failed = self.run_cmd('--apply')
        self.assertIn('LOOKUP-FAILED', failed)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'UNPAID')

    def test_ignores_orders_without_paypal_id_and_old_orders(self):
        self.pending(self.item())      # no attach -> nothing to look up
        text = self.run_cmd('--apply')
        self.assertIn('nothing to check', text)
        res = self.captured_but_unconfirmed()
        OrderInfo.objects.filter(pk=res.data['order_id']).update(
            created_at=OrderInfo.objects.get(pk=res.data['order_id']).created_at
            - __import__('datetime').timedelta(hours=100))
        self.assertIn('nothing to check', self.run_cmd('--apply'))
        self.assertIn('CAPTURED-UNPAID', self.run_cmd('--hours', '200', paypal=lambda pid: paypal_order(
            res.data['total_amount'], custom_id=res.data['order_number'])))


# ── The re-derived total must agree with checkout for every kind of order ───

class NoFalsePositiveReviewTests(_Base):
    """confirm re-derives the total from the items. If that ever disagreed with
    what create_pending charged, paying customers would land in manual review.
    These pin the two to each other for the discount shapes the shop runs."""

    def paid_normally(self, res):
        done = self.confirm(res)
        self.assertEqual(done.status_code, 200, done.data)
        order = OrderInfo.objects.get(pk=res.data['order_id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertFalse(order.needs_review, order.review_note)

    def test_percentage_frame_coupon(self):
        from General.models import Coupon
        Coupon.objects.create(code='TEN', online=True, frame_discount_type='Percentage',
                              frame_discount_amount=Decimal('10'))
        self.paid_normally(self.pending(self.item('80.15'), coupon_code='TEN'))

    def test_shipping_coupon_and_order_discount(self):
        from General.models import Coupon
        Coupon.objects.create(code='SHIP15', online=True, shipping_discount_type='Percentage',
                              shipping_discount_amount=Decimal('15'),
                              order_discount_type='Amount', order_discount_amount=Decimal('5'))
        self.paid_normally(self.pending(self.item('40.00'), coupon_code='SHIP15'))

    def test_bogo_two_pairs(self):
        from Order.test_bogo import _bogo_promo
        promo = _bogo_promo()
        a, b = self.item('60.00'), self.item('45.00')
        for cs in (a, b):
            cs.frame.productPromotion.add(promo)
        res = self.pending(a, b)
        self.assertEqual(res.data['applied_discount'], 'bogo')
        self.paid_normally(res)

    def test_canadian_ups_free_over_threshold_with_two_pairs(self):
        self.address = Address.objects.create(customer=self.user, **_address_fields(country='Canada'))
        res = self.pending(self.item('50.00'), self.item('50.00'), shipping_method='UPS')
        self.assertEqual(res.data['shipping_cost'], '0.00')
        self.paid_normally(res)

    def test_three_pairs_pay_shipping(self):
        res = self.pending(self.item('50.00'), self.item('50.00'), self.item('50.00'))
        self.assertEqual(res.data['shipping_cost'], '8.95')
        self.paid_normally(res)

    def test_guest_order(self):
        client = APIClient()
        client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        frame = _frame('AF-NOFP-G', Decimal('80.10'))
        cs = client.post('/api/order/createcompleteset', {
            'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json').data['id']
        client.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': cs}, format='json')
        res = client.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, 
            'complete_set_ids': [cs], 'email': 'g@example.com',
            'address_data': _address_fields(country='Canada'), 'shipping_method': 'UPS',
            'country': 'Canada'}, format='json')
        with mock.patch(FETCH, return_value=paypal_order(
                res.data['total_amount'], custom_id=res.data['order_number'])):
            done = client.post('/api/order/confirm_payment_guest', {
                'order_id': res.data['order_id'], 'paypal_order_id': 'PP-NOFP'}, format='json')
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'PAID')
