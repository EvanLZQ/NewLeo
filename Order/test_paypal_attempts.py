"""PayPal payment-attempt protection (hardening 1218).

* An order with an attempt marker / PayPal id / payment / review flag / legacy
  (unclassified) checkout is NEVER cancelled by any cancel path.
* begin_paypal_attempt is idempotent, owned, and refuses unpayable orders.
* attach_paypal_order is server-verified and never silently ignored.
"""
import datetime
import io
import uuid
from decimal import Decimal
from unittest import mock

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from General.models import Coupon, CouponRedemption
from Order import payments
from Order.models import CompleteSet, OrderInfo, OrderPayment
from Order.paypal_testkit import FETCH, CheckoutBase, pp_order
from Order.views import _cancel_orders


def _age(order_id, minutes):
    OrderInfo.objects.filter(pk=order_id).update(
        created_at=timezone.now() - datetime.timedelta(minutes=minutes))


class CancelPolicyTests(CheckoutBase):
    """payments.cancellation_block_reason, the single local policy."""

    def reason(self, **fields):
        data = self.pending()
        OrderInfo.objects.filter(pk=data['order_id']).update(**fields)
        return payments.cancellation_block_reason(self.order(data['order_id']))

    def test_fresh_v2_order_is_cancellable(self):
        self.assertIsNone(self.reason())

    def test_each_kind_of_evidence_blocks(self):
        self.assertEqual(self.reason(paypal_attempt_id=uuid.uuid4()), 'ATTEMPT_STARTED')
        self.assertEqual(self.reason(paypal_attempt_started_at=timezone.now()), 'ATTEMPT_STARTED')
        self.assertEqual(self.reason(paypal_order_id='PP-ABCDE'), 'ATTACHED')
        self.assertEqual(self.reason(needs_review=True), 'REVIEW')
        self.assertEqual(self.reason(payment_status='PAID'), 'PAID')
        self.assertEqual(self.reason(paypal_checkout_version=None), 'LEGACY')
        self.assertEqual(self.reason(paypal_checkout_version=7), 'LEGACY')

    def test_recorded_payment_blocks(self):
        data = self.pending()
        order = self.order(data['order_id'])
        OrderPayment.objects.create(transaction_id='T-1', order=order, payment_gateway='paypal')
        self.assertEqual(payments.cancellation_block_reason(order), 'PAYMENT_RECORDED')

    def test_policy_never_calls_paypal(self):
        data = self.pending()
        OrderInfo.objects.filter(pk=data['order_id']).update(paypal_order_id='PP-ABCDE')
        with mock.patch(FETCH) as fetch:
            self.assertTrue(payments.payment_in_flight(self.order(data['order_id'])))
            _cancel_orders(OrderInfo.objects.filter(pk=data['order_id']))
        fetch.assert_not_called()

    def test_paypal_status_never_authorises_release(self):
        """CREATED / SAVED / VOIDED / lookup failure: all protected."""
        data = self.pending()
        OrderInfo.objects.filter(pk=data['order_id']).update(paypal_order_id='PP-ABCDE')
        for status in ('CREATED', 'SAVED', 'VOIDED', None):
            with mock.patch(FETCH, return_value=None if status is None
                            else {'status': status}):
                held = _cancel_orders(OrderInfo.objects.filter(pk=data['order_id']))
            self.assertEqual(list(held), [data['order_id']], status)
            self.assertEqual(self.order(data['order_id']).order_status, 'PROCESSING')


class EveryCancelPathRespectsAttemptTests(CheckoutBase):
    """A registered attempt (no PayPal id yet) survives every release path."""

    def started(self, *sets):
        data = self.pending(*sets)
        attempt, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 200, res.data)
        return data, attempt

    def assertProtected(self, data, items):
        order = self.order(data['order_id'])
        self.assertEqual(order.order_status, 'PROCESSING')
        self.assertIsNotNone(order.paypal_attempt_id)
        self.assertEqual(
            sorted(CompleteSet.objects.filter(order=order).values_list('id', flat=True)),
            sorted(cs.id for cs in items))

    def test_fresh_order_cancels_normally(self):
        cs = self.make_set()
        data = self.pending(cs)
        res = self.client.delete('/api/order/cancel_pending/%d' % data['order_id'])
        self.assertEqual(res.status_code, 204)
        self.assertEqual(self.order(data['order_id']).order_status, 'CANCELED')
        self.assertIsNone(CompleteSet.objects.get(pk=cs.pk).order_id)

    def test_explicit_cancel_refused_with_recovery_info(self):
        cs = self.make_set()
        data, _ = self.started(cs)
        res = self.client.delete('/api/order/cancel_pending/%d' % data['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'payment_in_progress')
        self.assertEqual(res.data['order_number'], data['order_number'])
        self.assertEqual(res.data['payment_state'], 'unresolved')
        self.assertFalse(res.data['can_retry_payment'])
        self.assertProtected(data, [cs])

    def test_new_pending_for_the_same_items_refused(self):
        cs = self.make_set()
        data, _ = self.started(cs)
        res = self.client.post('/api/order/create_pending', {
            'complete_set_ids': [cs.id], 'address_id': self.address.id,
            'shipping_method': 'Priority Shipping', 'country': 'United States',
            'paypal_checkout_version': 2}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'payment_in_progress')
        self.assertProtected(data, [cs])

    def test_stale_unrelated_attempt_is_untouched_and_does_not_block_other_items(self):
        """Signed-in rule: only the affected items are locked."""
        cs = self.make_set()
        data, _ = self.started(cs)
        _age(data['order_id'], 120)
        other = self.make_set('55.00')
        fresh = self.pending(other)
        self.assertEqual(fresh['complete_set_ids'], [other.id])
        self.assertProtected(data, [cs])

    def test_cart_item_delete_and_edit_refused(self):
        cs = self.make_set()
        data, _ = self.started(cs)
        res = self.client.delete('/api/order/deletecompleteset/%d' % cs.id)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'payment_in_progress')
        res = self.client.patch('/api/order/updatecompleteset/%d' % cs.id,
                                {'sub_total': '1.00'}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertTrue(CompleteSet.objects.filter(pk=cs.pk).exists())
        self.assertProtected(data, [cs])

    def test_prescription_edit_refused(self):
        from Prescription.models import PrescriptionInfo
        cs = self.make_set()
        rx = PrescriptionInfo.objects.create(customer=self.user, nickname='Rx')
        CompleteSet.objects.filter(pk=cs.pk).update(prescription=rx)
        data, _ = self.started(cs)
        res = self.client.patch('/api/prescriptions/%d' % rx.id, {'nickname': 'new'},
                                format='json')
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data['code'], 'payment_in_progress')
        rx.refresh_from_db()
        self.assertEqual(rx.nickname, 'Rx')
        self.assertProtected(data, [cs])

    def test_stale_cleanup_command_skips_and_reports_it(self):
        cs = self.make_set()
        data, _ = self.started(cs)
        _age(data['order_id'], 120)
        out = io.StringIO()
        call_command('cancel_stale_pending_orders', '--apply', stdout=out)
        self.assertIn('KEPT-ATTEMPT_STARTED', out.getvalue())
        self.assertNotIn('CANCELED ', out.getvalue().replace('KEPT', ''))
        self.assertProtected(data, [cs])

    def test_include_unverified_cannot_bypass_the_marker(self):
        cs = self.make_set()
        data, _ = self.started(cs)
        _age(data['order_id'], 120)
        out = io.StringIO()
        call_command('cancel_stale_pending_orders', '--apply', '--include-unverified', stdout=out)
        self.assertIn('ignored', out.getvalue())
        self.assertProtected(data, [cs])

    def test_stale_cleanup_still_cancels_untouched_v2_orders(self):
        cs = self.make_set()
        data = self.pending(cs)
        _age(data['order_id'], 120)
        out = io.StringIO()
        call_command('cancel_stale_pending_orders', '--apply', stdout=out)
        self.assertEqual(self.order(data['order_id']).order_status, 'CANCELED')

    def test_unresolved_attempt_older_than_escalation_is_reported_but_protected(self):
        cs = self.make_set()
        data, _ = self.started(cs)
        _age(data['order_id'], 60 * 30)
        OrderInfo.objects.filter(pk=data['order_id']).update(
            paypal_attempt_started_at=timezone.now() - datetime.timedelta(hours=30))
        out = io.StringIO()
        call_command('cancel_stale_pending_orders', '--apply', stdout=out)
        self.assertIn('ESCALATE', out.getvalue())
        self.assertProtected(data, [cs])

    def test_attached_created_order_protected_without_calling_paypal(self):
        cs = self.make_set()
        data, attempt = self.started(cs)
        res = self.attach(data['order_id'], attempt,
                          paypal=pp_order(data['total_amount'], data['order_number']))
        self.assertEqual(res.status_code, 200, res.data)
        with mock.patch(FETCH) as fetch:
            res = self.client.delete('/api/order/cancel_pending/%d' % data['order_id'])
        self.assertEqual(res.status_code, 409)
        fetch.assert_not_called()
        self.assertProtected(data, [cs])

    def test_review_and_recorded_payment_orders_are_never_cancelled(self):
        cs = self.make_set()
        data = self.pending(cs)
        OrderInfo.objects.filter(pk=data['order_id']).update(needs_review=True)
        res = self.client.delete('/api/order/cancel_pending/%d' % data['order_id'])
        self.assertEqual(res.status_code, 409)

    def test_legacy_pending_is_protected_on_every_path(self):
        cs = self.make_set()
        data = self.pending(cs, version=None)
        self.assertIsNone(data['paypal_checkout_version'])
        self.assertEqual(self.client.delete(
            '/api/order/cancel_pending/%d' % data['order_id']).status_code, 409)
        self.assertEqual(self.client.delete(
            '/api/order/deletecompleteset/%d' % cs.id).status_code, 409)
        _age(data['order_id'], 120)
        out = io.StringIO()
        call_command('cancel_stale_pending_orders', '--apply', stdout=out)
        self.assertIn('KEPT-LEGACY', out.getvalue())
        self.assertEqual(self.order(data['order_id']).order_status, 'PROCESSING')

    def test_guest_replacement_and_cancel_refused(self):
        guest = self.guest_client()
        first = self.guest_pending(guest)
        attempt, res = self.begin(first['order_id'], client=guest,
                                  path='begin_paypal_attempt_guest')
        self.assertEqual(res.status_code, 200, res.data)
        # A different basket in the same session must not replace it.
        from Order.tests import _address_fields, _frame
        frame = _frame('GR-%s' % uuid.uuid4().hex[:8], Decimal('60.00'))
        created = guest.post('/api/order/createcompleteset',
                             {'frame': {'sku': frame.sku}, 'sub_total': '1.00'}, format='json')
        res = guest.post('/api/order/create_pending_guest', {
            'complete_set_ids': [created.data['id']], 'email': 'guest@example.com',
            'address_data': _address_fields(), 'shipping_method': 'Priority Shipping',
            'paypal_checkout_version': 2}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'payment_in_progress')
        res = guest.delete('/api/order/cancel_pending_guest/%d' % first['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.order(first['order_id']).order_status, 'PROCESSING')

    def test_failed_attachment_then_replacement_keeps_the_original(self):
        """Attachment network failure (no id) followed by a replacement checkout."""
        guest = self.guest_client()
        first = self.guest_pending(guest)
        attempt, _ = self.begin(first['order_id'], client=guest,
                                path='begin_paypal_attempt_guest')
        res = self.attach(first['order_id'], attempt, client=guest, paypal=None,
                          path='attach_paypal_order_guest')
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data['code'], 'paypal_verification_unavailable')
        res = guest.delete('/api/order/cancel_pending_guest/%d' % first['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.order(first['order_id']).order_status, 'PROCESSING')

    @override_settings(PAYPAL_REQUIRE_ATTEMPT_PROTOCOL=True)
    def test_legacy_create_pending_refused_once_enforced(self):
        cs = self.make_set()
        res = self.client.post('/api/order/create_pending', {
            'complete_set_ids': [cs.id], 'address_id': self.address.id,
            'shipping_method': 'Priority Shipping'}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'checkout_update_required')
        self.assertFalse(OrderInfo.objects.filter(customer=self.user).exists())

    def test_unsupported_protocol_version_refused(self):
        cs = self.make_set()
        res = self.client.post('/api/order/create_pending', {
            'complete_set_ids': [cs.id], 'address_id': self.address.id,
            'shipping_method': 'Priority Shipping', 'paypal_checkout_version': 9},
            format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'checkout_update_required')


class BeginAttemptTests(CheckoutBase):
    def test_begin_persists_marker_and_returns_metadata(self):
        data = self.pending()
        attempt, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data, {
            'attempt_id': attempt, 'order_id': data['order_id'],
            'order_number': data['order_number'], 'amount': data['total_amount'],
            'currency': 'USD', 'state': 'started'})
        order = self.order(data['order_id'])
        self.assertEqual(str(order.paypal_attempt_id), attempt)
        self.assertIsNotNone(order.paypal_attempt_started_at)

    def test_same_attempt_is_idempotent(self):
        data = self.pending()
        attempt, first = self.begin(data['order_id'])
        started = self.order(data['order_id']).paypal_attempt_started_at
        _, second = self.begin(data['order_id'], attempt)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.data, first.data)
        self.assertEqual(self.order(data['order_id']).paypal_attempt_started_at, started)

    def test_different_attempt_is_payment_in_progress(self):
        data = self.pending()
        attempt, _ = self.begin(data['order_id'])
        _, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'payment_in_progress')
        self.assertEqual(str(self.order(data['order_id']).paypal_attempt_id), attempt)

    def test_same_attempt_after_attach_reports_attached_not_a_new_order(self):
        data = self.pending()
        attempt, _ = self.begin(data['order_id'])
        self.attach(data['order_id'], attempt,
                    paypal=pp_order(data['total_amount'], data['order_number']))
        with mock.patch(FETCH, return_value=pp_order(data['total_amount'], data['order_number'])):
            _, res = self.begin(data['order_id'], attempt)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['state'], 'attached')
        self.assertEqual(res.data['paypal_order_id'], 'PP-TEST-1')

    def test_resume_of_an_approved_paypal_order_is_payment_in_progress(self):
        data = self.pending()
        attempt, _ = self.begin(data['order_id'])
        self.attach(data['order_id'], attempt,
                    paypal=pp_order(data['total_amount'], data['order_number']))
        with mock.patch(FETCH, return_value=pp_order(
                data['total_amount'], data['order_number'], status='APPROVED')):
            _, res = self.begin(data['order_id'], attempt)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'payment_in_progress')
        self.assertFalse(res.data['can_retry_payment'])

    def test_resume_needs_paypal_to_answer(self):
        data = self.pending()
        attempt, _ = self.begin(data['order_id'])
        self.attach(data['order_id'], attempt,
                    paypal=pp_order(data['total_amount'], data['order_number']))
        with mock.patch(FETCH, return_value=None):
            _, res = self.begin(data['order_id'], attempt)
        self.assertEqual(res.status_code, 503)

    def test_resume_rechecks_the_coupon(self):
        # coupon rules run again on resume (same recheck as a first begin)
        data = self.pending()
        attempt, _ = self.begin(data['order_id'])
        self.attach(data['order_id'], attempt,
                    paypal=pp_order(data['total_amount'], data['order_number']))
        from General import coupon_rules
        err = coupon_rules.CouponRuleError('coupon_used_up', 'used up')
        with mock.patch(FETCH, return_value=pp_order(data['total_amount'], data['order_number'])), \
                mock.patch.object(coupon_rules, 'recheck_order_coupon', side_effect=err):
            _, res = self.begin(data['order_id'], attempt)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'coupon_used_up')

    def test_invalid_input(self):
        data = self.pending()
        for bad in ('not-a-uuid', '', None, 5):
            res = self.client.post('/api/order/begin_paypal_attempt', {
                'order_id': data['order_id'], 'attempt_id': bad}, format='json')
            self.assertEqual(res.status_code, 400, bad)
            self.assertEqual(res.data['code'], 'invalid_attempt_id')
        res = self.client.post('/api/order/begin_paypal_attempt',
                               {'attempt_id': str(uuid.uuid4())}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIsNone(self.order(data['order_id']).paypal_attempt_id)

    def test_cancelled_paid_and_review_orders_refused(self):
        for fields in ({'order_status': 'CANCELED'}, {'payment_status': 'PAID'},
                       {'needs_review': True}):
            data = self.pending()
            OrderInfo.objects.filter(pk=data['order_id']).update(**fields)
            _, res = self.begin(data['order_id'])
            self.assertEqual(res.status_code, 409, fields)
            self.assertEqual(res.data['code'], 'order_not_payable', fields)
            self.assertIsNone(self.order(data['order_id']).paypal_attempt_id)

    def test_other_customers_order_is_not_found(self):
        from django.contrib.auth import get_user_model
        data = self.pending()
        other = get_user_model().objects.create_user(username='o@example.com', password='x-pass-123')
        client = self.guest_client()
        client.force_login(other)
        _, res = self.begin(data['order_id'], client=client)
        self.assertEqual(res.status_code, 404)
        self.assertIsNone(self.order(data['order_id']).paypal_attempt_id)

    def test_expected_account_mismatch_refused_before_any_write(self):
        data = self.pending()
        attempt = str(uuid.uuid4())
        res = self.client.post(
            '/api/order/begin_paypal_attempt',
            {'order_id': data['order_id'], 'attempt_id': attempt}, format='json',
            HTTP_X_EXPECTED_ACCOUNT=str(self.user.pk + 1000))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'account_changed')
        self.assertIsNone(self.order(data['order_id']).paypal_attempt_id)
        res = self.client.post(
            '/api/order/begin_paypal_attempt',
            {'order_id': data['order_id'], 'attempt_id': attempt}, format='json',
            HTTP_X_EXPECTED_ACCOUNT=str(self.user.pk))
        self.assertEqual(res.status_code, 200)

    def test_guest_session_must_own_the_order(self):
        guest = self.guest_client()
        first = self.guest_pending(guest)
        stranger = self.guest_client()
        _, res = self.begin(first['order_id'], client=stranger,
                            path='begin_paypal_attempt_guest')
        self.assertEqual(res.status_code, 404)
        _, res = self.begin(first['order_id'], client=guest, path='begin_paypal_attempt_guest')
        self.assertEqual(res.status_code, 200)

    def test_guest_order_converted_to_account_is_not_found_for_the_session(self):
        guest = self.guest_client()
        first = self.guest_pending(guest)
        OrderInfo.objects.filter(pk=first['order_id']).update(customer=self.user)
        _, res = self.begin(first['order_id'], client=guest, path='begin_paypal_attempt_guest')
        self.assertEqual(res.status_code, 404)

    def test_changed_checkout_refused_before_paypal_opens(self):
        data = self.pending()
        # The item's priced total moved under the pending order.
        CompleteSet.objects.filter(order_id=data['order_id']).update(sub_total=Decimal('500.00'))
        _, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'checkout_changed')
        self.assertIsNone(self.order(data['order_id']).paypal_attempt_id)

    def test_status_endpoints_are_read_only(self):
        data = self.pending()
        res = self.client.get('/api/order/paypal_attempt_status?order_id=%d' % data['order_id'])
        self.assertEqual(res.data['state'], 'none')
        self.assertTrue(res.data['can_retry_payment'])
        attempt, _ = self.begin(data['order_id'])
        with mock.patch(FETCH) as fetch:
            res = self.client.get('/api/order/paypal_attempt_status?order_id=%d' % data['order_id'])
        fetch.assert_not_called()
        self.assertEqual(res.data['state'], 'started')
        self.assertEqual(res.data['attempt_id'], attempt)
        self.assertFalse(res.data['can_retry_payment'])
        self.assertEqual(self.client.get(
            '/api/order/paypal_attempt_status?order_id=999999').status_code, 404)
        guest = self.guest_client()
        first = self.guest_pending(guest)
        res = guest.get('/api/order/paypal_attempt_status_guest?order_id=%d' % first['order_id'])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['state'], 'none')
        self.assertEqual(guest.get(
            '/api/order/paypal_attempt_status_guest?order_id=%d' % data['order_id']).status_code, 404)


class AttachTests(CheckoutBase):
    def setUp(self):
        super().setUp()
        self.data = self.pending()
        self.order_id = self.data['order_id']
        self.attempt, _ = self.begin(self.order_id)

    def good(self, **kw):
        return pp_order(self.data['total_amount'], self.data['order_number'], **kw)

    def test_verified_attach_stores_the_id(self):
        res = self.attach(self.order_id, self.attempt, paypal=self.good())
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data, {
            'ok': True, 'verified': True, 'paypal_order_id': 'PP-TEST-1',
            'order_number': self.data['order_number'], 'attempt_id': self.attempt})
        self.assertEqual(self.order(self.order_id).paypal_order_id, 'PP-TEST-1')

    def test_same_attachment_twice_is_idempotent_but_reverified(self):
        self.attach(self.order_id, self.attempt, paypal=self.good())
        with mock.patch(FETCH, return_value=self.good()) as fetch:
            res = self.client.post('/api/order/attach_paypal_order', {
                'order_id': self.order_id, 'attempt_id': self.attempt,
                'paypal_order_id': 'PP-TEST-1'}, format='json')
        self.assertEqual(res.status_code, 200)
        fetch.assert_called_once()
        self.assertEqual(self.order(self.order_id).paypal_order_id, 'PP-TEST-1')

    def test_reattach_of_an_approved_paypal_order_goes_to_recovery(self):
        self.attach(self.order_id, self.attempt, paypal=self.good())
        with mock.patch(FETCH, return_value=self.good(status='APPROVED')):
            res = self.client.post('/api/order/attach_paypal_order', {
                'order_id': self.order_id, 'attempt_id': self.attempt,
                'paypal_order_id': 'PP-TEST-1'}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'payment_in_progress')

    def test_different_paypal_id_never_replaces_an_attached_one(self):
        self.attach(self.order_id, self.attempt, paypal=self.good())
        res = self.attach(self.order_id, self.attempt, pid='PP-OTHER-2',
                          paypal=self.good(pid='PP-OTHER-2'))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'paypal_attempt_mismatch')
        self.assertEqual(self.order(self.order_id).paypal_order_id, 'PP-TEST-1')

    def test_wrong_attempt_and_missing_attempt_refused(self):
        res = self.attach(self.order_id, str(uuid.uuid4()), paypal=self.good())
        self.assertEqual(res.data['code'], 'paypal_attempt_mismatch')
        res = self.attach(self.order_id, None, paypal=self.good())
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'paypal_attempt_mismatch')
        self.assertEqual(self.order(self.order_id).paypal_order_id, '')

    def test_attempt_that_was_never_registered_refused(self):
        other = self.pending()
        res = self.attach(other['order_id'], str(uuid.uuid4()),
                          paypal=pp_order(other['total_amount'], other['order_number']))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'paypal_attempt_mismatch')

    def test_legacy_attach_without_attempt_is_still_verified(self):
        legacy = self.pending(version=None)
        res = self.attach(legacy['order_id'], None,
                          paypal=pp_order(legacy['total_amount'], legacy['order_number']))
        self.assertEqual(res.status_code, 200, res.data)
        bad = self.pending(version=None)
        res = self.attach(bad['order_id'], None,
                          paypal=pp_order('1.00', bad['order_number']))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'paypal_amount_mismatch')

    def test_verification_matrix_blocks_the_sdk(self):
        number, total = self.data['order_number'], Decimal(self.data['total_amount'])
        cases = {
            'underpay': (pp_order(total - Decimal('0.01'), number), 'paypal_amount_mismatch'),
            'overpay': (pp_order(total + Decimal('0.01'), number), 'paypal_amount_mismatch'),
            'cad': (pp_order(total, number, unit_currency='CAD'), 'paypal_amount_mismatch'),
            'excess precision': (pp_order(total, number, unit_value=str(total) + '1'),
                                 'invalid_paypal_order'),
            'nan': (pp_order(total, number, unit_value='NaN'), 'invalid_paypal_order'),
            'infinity': (pp_order(total, number, unit_value='Infinity'), 'invalid_paypal_order'),
            'extra unit': (pp_order(total, number, extra_units=1), 'paypal_amount_mismatch'),
            'no binding': (pp_order(total, number, custom_id=False, invoice_id=False),
                           'paypal_binding_mismatch'),
            'wrong custom_id': (pp_order(total, number, custom_id='ELW-NOPE'),
                                'paypal_binding_mismatch'),
            'conflicting invoice_id': (pp_order(total, number, invoice_id='ELW-NOPE'),
                                       'paypal_binding_mismatch'),
            'wrong id': (pp_order(total, number, pid='PP-SOMEONE-ELSE'), 'invalid_paypal_order'),
            'approved already': (pp_order(total, number, status='APPROVED'),
                                 'payment_in_progress'),
            'voided': (pp_order(total, number, status='VOIDED'), 'invalid_paypal_order'),
            'no amount': ({**pp_order(total, number), 'purchase_units': [{'custom_id': number}]},
                          'invalid_paypal_order'),
            'garbage': ({'id': 'PP-TEST-1'}, 'invalid_paypal_order'),
        }
        for name, (paypal, code) in cases.items():
            res = self.attach(self.order_id, self.attempt, paypal=paypal)
            self.assertEqual(res.data.get('code'), code, name)
            self.assertGreaterEqual(res.status_code, 400, name)
            self.assertEqual(self.order(self.order_id).paypal_order_id, '', name)

    @override_settings(PAYPAL_MERCHANT_ID='MERCHANT-1')
    def test_merchant_is_pinned_when_configured(self):
        res = self.attach(self.order_id, self.attempt, paypal=self.good(merchant='SOMEONE-ELSE'))
        self.assertEqual(res.data['code'], 'paypal_binding_mismatch')
        res = self.attach(self.order_id, self.attempt, paypal=self.good())
        self.assertEqual(res.data['code'], 'paypal_binding_mismatch')   # no payee at all
        res = self.attach(self.order_id, self.attempt, paypal=self.good(merchant='MERCHANT-1'))
        self.assertEqual(res.status_code, 200)

    def test_paypal_unreachable_is_503_and_stores_nothing(self):
        res = self.attach(self.order_id, self.attempt, paypal=None)
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data['code'], 'paypal_verification_unavailable')
        self.assertEqual(self.order(self.order_id).paypal_order_id, '')

    def test_malformed_ids_and_unknown_order(self):
        res = self.attach(self.order_id, self.attempt, pid='x', paypal=self.good())
        self.assertEqual(res.status_code, 400)
        res = self.attach(999999, self.attempt, paypal=self.good())
        self.assertEqual(res.status_code, 404)
        res = self.client.post('/api/order/attach_paypal_order', {
            'order_id': self.order_id, 'attempt_id': 'nope',
            'paypal_order_id': 'PP-TEST-1'}, format='json')
        self.assertEqual(res.data['code'], 'invalid_attempt_id')

    def test_cancelled_or_paid_order_refused(self):
        for fields in ({'order_status': 'CANCELED'}, {'payment_status': 'PAID'},
                       {'needs_review': True}):
            OrderInfo.objects.filter(pk=self.order_id).update(**fields)
            res = self.attach(self.order_id, self.attempt, paypal=self.good())
            self.assertEqual(res.status_code, 409, fields)
            self.assertEqual(res.data['code'], 'order_not_payable', fields)

    def test_total_changed_while_paypal_was_asked_refused(self):
        def changing_fetch(_pid):
            OrderInfo.objects.filter(pk=self.order_id).update(total_amount=Decimal('1.00'))
            return self.good()
        with mock.patch(FETCH, side_effect=changing_fetch):
            res = self.client.post('/api/order/attach_paypal_order', {
                'order_id': self.order_id, 'attempt_id': self.attempt,
                'paypal_order_id': 'PP-TEST-1'}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'checkout_changed')
        self.assertEqual(self.order(self.order_id).paypal_order_id, '')

    def test_guest_attach(self):
        guest = self.guest_client()
        first = self.guest_pending(guest)
        attempt, _ = self.begin(first['order_id'], client=guest, path='begin_paypal_attempt_guest')
        res = self.attach(first['order_id'], attempt, client=guest,
                          path='attach_paypal_order_guest',
                          paypal=pp_order(first['total_amount'], first['order_number']))
        self.assertEqual(res.status_code, 200, res.data)
        stranger = self.guest_client()
        res = self.attach(first['order_id'], attempt, client=stranger,
                          path='attach_paypal_order_guest',
                          paypal=pp_order(first['total_amount'], first['order_number']))
        self.assertEqual(res.status_code, 404)

    def test_expected_account_mismatch_refused(self):
        res = self.client.post('/api/order/attach_paypal_order', {
            'order_id': self.order_id, 'attempt_id': self.attempt,
            'paypal_order_id': 'PP-TEST-1'}, format='json',
            HTTP_X_EXPECTED_ACCOUNT=str(self.user.pk + 5))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'account_changed')


class CouponRecheckBeforePayPalTests(CheckoutBase):
    """Single-use coupon: eligibility is re-checked when PayPal is about to open."""

    def setUp(self):
        super().setUp()
        self.coupon = Coupon.objects.create(
            code='ONEUSE', online=True, usage_limit_total=1)

    def coupon_order(self):
        data = self.pending(coupon_code='ONEUSE')
        self.assertEqual(data['coupon_code'], 'ONEUSE')
        return data

    def use_up(self):
        other = OrderInfo.objects.create(
            customer=None, email='someone@example.com', order_number='ELW-OTHER-1',
            order_status='PROCESSING', payment_status='PAID', payment_type='paypal',
            sub_total=1, shipping_cost=0, total_amount=1, refound_status='',
            refound_amount=0, comment='')
        CouponRedemption.objects.create(coupon=self.coupon, order=other, email='someone@example.com')

    def test_coupon_used_up_between_checkout_and_paypal_blocks_begin(self):
        data = self.coupon_order()
        self.use_up()
        _, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'coupon_used_up')
        self.assertIsNone(self.order(data['order_id']).paypal_attempt_id)

    def test_coupon_switched_off_or_expired_blocks_begin(self):
        data = self.coupon_order()
        Coupon.objects.filter(pk=self.coupon.pk).update(online=False)
        _, res = self.begin(data['order_id'])
        self.assertEqual(res.data['code'], 'invalid_coupon')
        Coupon.objects.filter(pk=self.coupon.pk).update(
            online=True, expire_date=datetime.date(2020, 1, 1))
        _, res = self.begin(data['order_id'])
        self.assertEqual(res.data['code'], 'coupon_expired')

    def test_coupon_used_up_between_begin_and_attach_blocks_attach(self):
        data = self.coupon_order()
        attempt, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 200)
        self.use_up()
        res = self.attach(data['order_id'], attempt,
                          paypal=pp_order(data['total_amount'], data['order_number']))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'coupon_used_up')
        self.assertEqual(self.order(data['order_id']).paypal_order_id, '')
