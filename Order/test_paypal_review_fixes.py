"""Regression tests for the review of the PayPal hardening (findings 1-15)."""
import io
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.checks import Tags, registry
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from Order import payments
from Order.models import CompleteSet, OrderInfo, OrderPayment
from Order.paypal_testkit import CheckoutBase, FETCH, pp_order


def ago(**kw):
    return timezone.now() - timedelta(**kw)


class Base(CheckoutBase):
    def setUp(self):
        super().setUp()
        self.data = self.pending()
        self.oid, self.number, self.total = (
            self.data['order_id'], self.data['order_number'], self.data['total_amount'])

    def attached(self, **kw):
        attempt, _ = self.begin(self.oid)
        res = self.attach(self.oid, attempt, paypal=pp_order(self.total, self.number, **kw))
        self.assertEqual(res.status_code, 200, res.data)
        return attempt

    def run_cmd(self, name, paypal, *args):
        out = io.StringIO()
        with mock.patch(FETCH, return_value=paypal), \
                self.captureOnCommitCallbacks(execute=True):
            call_command(name, *args, stdout=out)
        return out.getvalue()

    def age(self, **kw):
        when = ago(**kw)
        OrderInfo.objects.filter(pk=self.oid).update(created_at=when, paypal_attempt_started_at=when)


# 1 ─ merchant / binding fail closed ───────────────────────────────────────────
class FailClosedConfigTests(Base):
    @override_settings(PAYPAL_REQUIRE_MERCHANT_ID=True, PAYPAL_MERCHANT_ID='')
    def test_v2_attach_refused_without_merchant_configuration(self):
        attempt, _ = self.begin(self.oid)
        res = self.attach(self.oid, attempt, paypal=pp_order(self.total, self.number))
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data['code'], 'paypal_not_configured')
        self.assertEqual(self.order(self.oid).paypal_order_id, '')

    @override_settings(PAYPAL_REQUIRE_MERCHANT_ID=True, PAYPAL_MERCHANT_ID='M-1')
    def test_v2_attach_requires_the_payee_when_merchant_configured(self):
        attempt, _ = self.begin(self.oid)
        res = self.attach(self.oid, attempt, paypal=pp_order(self.total, self.number))
        self.assertEqual(res.status_code, 409)
        res = self.attach(self.oid, attempt,
                          paypal=pp_order(self.total, self.number, merchant='M-1'))
        self.assertEqual(res.status_code, 200)

    @override_settings(PAYPAL_REQUIRE_MERCHANT_ID=True, PAYPAL_MERCHANT_ID='')
    def test_v2_settlement_refused_without_merchant_configuration(self):
        res = self.confirm(self.oid, 'PP-TEST-1',
                           pp_order(self.total, self.number, status='COMPLETED'))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.order(self.oid).payment_status, 'UNPAID')

    @override_settings(PAYPAL_REQUIRE_MERCHANT_ID=True, PAYPAL_MERCHANT_ID='')
    def test_legacy_order_settlement_unchanged_without_merchant(self):
        OrderInfo.objects.filter(pk=self.oid).update(paypal_checkout_version=None)
        res = self.confirm(self.oid, 'PP-TEST-1',
                           pp_order(self.total, self.number, status='COMPLETED'))
        self.assertEqual(res.status_code, 200, res.data)

    @override_settings(PAYPAL_REQUIRE_ORDER_BINDING=False)
    def test_v2_binding_is_mandatory_even_when_the_flag_is_off(self):
        res = self.confirm(self.oid, 'PP-TEST-1', pp_order(
            self.total, self.number, status='COMPLETED', custom_id=False, invoice_id=False))
        self.assertEqual(res.status_code, 400)
        self.assertFalse(OrderPayment.objects.exists())

    @override_settings(PAYPAL_REQUIRE_ORDER_BINDING=False)
    def test_legacy_binding_still_follows_the_flag(self):
        OrderInfo.objects.filter(pk=self.oid).update(paypal_checkout_version=None)
        res = self.confirm(self.oid, 'PP-TEST-1', pp_order(
            self.total, self.number, status='COMPLETED', custom_id=False, invoice_id=False))
        self.assertEqual(res.status_code, 200, res.data)

    @override_settings(PAYPAL_MERCHANT_ID='', PAYPAL_REQUIRE_MERCHANT_ID=True,
                       PAYPAL_REQUIRE_ORDER_BINDING=False, PAYPAL_WEBHOOK_ID='')
    def test_deploy_check_reports_missing_configuration(self):
        found = registry.run_checks(tags=[Tags.security], include_deployment_checks=True)
        ids = {m.id for m in found}
        self.assertIn('order.E001', ids)
        self.assertIn('order.W001', ids)
        self.assertIn('order.W002', ids)

    @override_settings(PAYPAL_MERCHANT_ID='M-1', PAYPAL_REQUIRE_MERCHANT_ID=True,
                       PAYPAL_REQUIRE_ORDER_BINDING=True, PAYPAL_WEBHOOK_ID='W',
                       ADMINS=[('t', 'ops@example.com')])
    def test_deploy_check_quiet_when_configured(self):
        found = registry.run_checks(tags=[Tags.security], include_deployment_checks=True)
        self.assertFalse({m.id for m in found if m.id.startswith('order.')})


# 2/3/11 ─ escalation semantics ────────────────────────────────────────────────
@override_settings(ADMINS=[('t', 'ops@example.com')])
class EscalationTests(Base):
    def test_escalated_unpaid_attempt_is_unresolved_not_received(self):
        self.attached()
        self.age(hours=30)
        out = self.run_cmd('reconcile_paypal_orders', pp_order(self.total, self.number), '--apply')
        self.assertIn('ESCALATED-24H', out)
        order = self.order(self.oid)
        self.assertTrue(order.needs_review)
        res = self.client.get('/api/order/paypal_attempt_status', {'order_id': self.oid})
        self.assertEqual(res.data['state'], 'unresolved')
        self.assertFalse(res.data['can_retry_payment'])
        self.assertFalse(OrderPayment.objects.filter(order=order).exists())
        # staff mail says unresolved, never "captured" / ship / refund advice
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('unresolved', mail.outbox[0].subject)
        self.assertNotIn('captured PayPal payment', mail.outbox[0].subject)
        self.assertIn('No captured payment is recorded', mail.outbox[0].body)
        # cancelling is still refused, and does not claim money was received
        res = self.client.delete('/api/order/cancel_pending/%d' % self.oid)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['payment_state'], 'unresolved')

    def test_review_with_recorded_payment_is_received(self):
        self.attached()
        res = self.confirm(self.oid, 'PP-TEST-1', pp_order(
            self.total, self.number, status='COMPLETED', capture_value='1.00'))
        self.assertEqual(res.status_code, 202)
        res = self.client.get('/api/order/paypal_attempt_status', {'order_id': self.oid})
        self.assertEqual(res.data['state'], 'received')

    def test_escalation_is_sent_once(self):
        self.attached()
        self.age(hours=30)
        paypal = pp_order(self.total, self.number)
        self.run_cmd('reconcile_paypal_orders', paypal, '--apply')
        self.run_cmd('reconcile_paypal_orders', paypal, '--apply')
        self.assertEqual(len(mail.outbox), 1)

    def test_escalated_attempt_that_later_captures_is_settled(self):
        self.attached()
        self.age(hours=30)
        self.run_cmd('reconcile_paypal_orders', pp_order(self.total, self.number), '--apply')
        self.assertTrue(self.order(self.oid).needs_review)
        out = self.run_cmd('reconcile_paypal_orders',
                           pp_order(self.total, self.number, status='COMPLETED'), '--apply')
        self.assertIn('CAPTURED-UNPAID', out)
        order = self.order(self.oid)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertFalse(order.needs_review)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)

    def test_escalated_attempt_with_wrong_capture_is_recorded_for_review(self):
        self.attached()
        self.age(hours=30)
        self.run_cmd('reconcile_paypal_orders', pp_order(self.total, self.number), '--apply')
        out = self.run_cmd('reconcile_paypal_orders', pp_order(
            self.total, self.number, status='COMPLETED', capture_value='5.00'), '--apply')
        self.assertIn('CAPTURED-MISMATCH', out)
        order = self.order(self.oid)
        self.assertTrue(order.needs_review)
        self.assertEqual(OrderPayment.objects.get(order=order).transaction_amount, 5)

    def test_payment_recorded_review_orders_are_not_resettled(self):
        # (R3-2: they ARE re-asked, but only to record further captures, never re-settled.)
        self.attached()
        mismatch = pp_order(self.total, self.number, status='COMPLETED', capture_value='1.00')
        self.confirm(self.oid, 'PP-TEST-1', mismatch)
        out = self.run_cmd('reconcile_paypal_orders', mismatch, '--apply')
        self.assertIn('NEEDS-REVIEW', out)
        self.assertNotIn('EXTRA-CAPTURE', out)
        self.assertNotIn('CAPTURED-MISMATCH', out)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        # a failed re-check is reported but never escalates an order staff already hold
        out = self.run_cmd('reconcile_paypal_orders', None, '--apply')
        self.assertNotIn('ESCALATED-24H', out)

    def test_lookup_failure_still_escalates_after_24h(self):
        self.attached()
        self.age(hours=30)
        out = self.run_cmd('reconcile_paypal_orders', None, '--apply')
        self.assertIn('LOOKUP-FAILED', out)
        self.assertIn('ESCALATED-24H', out)
        self.assertTrue(self.order(self.oid).needs_review)

    def test_pending_capture_still_escalates_after_24h(self):
        self.attached()
        self.age(hours=30)
        out = self.run_cmd('reconcile_paypal_orders', pp_order(
            self.total, self.number, status='COMPLETED', capture_status='PENDING'), '--apply')
        self.assertIn('CAPTURE-PENDING', out)
        self.assertIn('ESCALATED-24H', out)
        self.assertTrue(self.order(self.oid).needs_review)


# 4 ─ batching ─────────────────────────────────────────────────────────────────
class BatchingTests(Base):
    def test_reconcile_reaches_actionable_orders_behind_many_protected_ones(self):
        # three older protected attempts (attached, young) then a captured one
        protected = []
        for _ in range(3):
            data = self.pending()
            attempt, _ = self.begin(data['order_id'])
            self.attach(data['order_id'], attempt, pid='PP-P-%d' % data['order_id'],
                        paypal=pp_order(data['total_amount'], data['order_number'],
                                        pid='PP-P-%d' % data['order_id']))
            protected.append(data)
        self.attached()
        # the actionable order has the highest id
        captured = pp_order(self.total, self.number, status='COMPLETED')

        def fetch(pid):
            return captured if pid == 'PP-TEST-1' else None
        out = io.StringIO()
        with mock.patch(FETCH, side_effect=fetch):
            call_command('reconcile_paypal_orders', '--apply', '--limit', '2', stdout=out)
        self.assertEqual(self.order(self.oid).payment_status, 'PAID', out.getvalue())

    def test_cleanup_reaches_cancellable_orders_behind_protected_ones(self):
        for _ in range(3):
            data = self.pending()
            self.begin(data['order_id'])
            OrderInfo.objects.filter(pk=data['order_id']).update(created_at=ago(hours=2))
        safe = self.pending()
        OrderInfo.objects.filter(pk=safe['order_id']).update(created_at=ago(hours=2))
        out = io.StringIO()
        call_command('cancel_stale_pending_orders', '--apply', '--limit', '2', stdout=out)
        self.assertEqual(self.order(safe['order_id']).order_status, 'CANCELED', out.getvalue())


# 7 ─ attach needs a registered attempt for v2 ─────────────────────────────────
class AttachGateTests(Base):
    def test_v2_attach_without_begin_is_refused(self):
        for attempt in (None, '5f0a5f1e-0000-4000-8000-000000000001'):
            res = self.attach(self.oid, attempt, paypal=pp_order(self.total, self.number))
            self.assertEqual(res.status_code, 409, attempt)
            self.assertEqual(res.data['code'], 'paypal_attempt_mismatch')
        self.assertEqual(self.order(self.oid).paypal_order_id, '')

    def test_legacy_order_may_attach_without_an_attempt(self):
        OrderInfo.objects.filter(pk=self.oid).update(paypal_checkout_version=None)
        res = self.attach(self.oid, None, paypal=pp_order(self.total, self.number))
        self.assertEqual(res.status_code, 200, res.data)


# 9 ─ frame availability ───────────────────────────────────────────────────────
class FrameAvailabilityTests(Base):
    def _take_frame_offline(self):
        cs = CompleteSet.objects.filter(order_id=self.oid).first()
        cs.frame.online = False
        cs.frame.save()
        return cs

    def test_begin_refuses_an_offline_frame(self):
        cs = self._take_frame_offline()
        _, res = self.begin(self.oid)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'frame_unavailable')
        self.assertEqual(res.data['items'][0]['id'], cs.id)
        self.assertIsNone(self.order(self.oid).paypal_attempt_id)

    def test_attach_refuses_a_frame_that_went_offline_after_begin(self):
        attempt, _ = self.begin(self.oid)
        self._take_frame_offline()
        res = self.attach(self.oid, attempt, paypal=pp_order(self.total, self.number))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'frame_unavailable')
        self.assertEqual(self.order(self.oid).paypal_order_id, '')

    def test_resume_refuses_a_frame_that_went_offline(self):
        self.attached()
        self._take_frame_offline()
        with mock.patch(FETCH, return_value=pp_order(self.total, self.number)):
            _, res = self.begin(self.oid, str(self.order(self.oid).paypal_attempt_id))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'frame_unavailable')


# 10 ─ legacy missing-id ───────────────────────────────────────────────────────
class LegacyStatusTests(Base):
    def test_legacy_order_without_paypal_id_is_unresolved_not_none(self):
        OrderInfo.objects.filter(pk=self.oid).update(paypal_checkout_version=None)
        res = self.client.get('/api/order/paypal_attempt_status', {'order_id': self.oid})
        self.assertEqual(res.data['state'], 'unresolved')
        self.assertFalse(res.data['can_retry_payment'])

    def test_fresh_v2_order_is_none_and_retryable(self):
        res = self.client.get('/api/order/paypal_attempt_status', {'order_id': self.oid})
        self.assertEqual(res.data['state'], 'none')
        self.assertTrue(res.data['can_retry_payment'])


# 12 ─ merged guest hold ───────────────────────────────────────────────────────
class MergedGuestStatusTests(Base):
    def test_signed_in_status_sees_a_merged_guest_hold(self):
        guest = self.guest_client()
        first = self.guest_pending(guest)
        self.begin(first['order_id'], client=guest, path='begin_paypal_attempt_guest')
        res = self.client.get('/api/order/paypal_attempt_status', {'order_id': first['order_id']})
        self.assertEqual(res.status_code, 404)           # not yet claimed by this account
        CompleteSet.objects.filter(order_id=first['order_id']).update(created_by=self.user)
        res = self.client.get('/api/order/paypal_attempt_status', {'order_id': first['order_id']})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['state'], 'started')
        cancel = self.client.delete('/api/order/cancel_pending/%d' % first['order_id'])
        self.assertEqual(cancel.status_code, 409)


# 14 ─ additional capture ──────────────────────────────────────────────────────
@override_settings(PAYPAL_WEBHOOK_ID='WH-ID', ADMINS=[('t', 'ops@example.com')])
class AdditionalCaptureTests(Base):
    def hook(self, paypal, capture_id):
        event = {'id': 'WH-9', 'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': {
            'id': capture_id, 'custom_id': self.number,
            'supplementary_data': {'related_ids': {'order_id': 'PP-TEST-1'}}}}
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal), \
                self.captureOnCommitCallbacks(execute=True):
            return self.guest_client().post('/api/order/paypal_webhook', event, format='json')

    def test_second_capture_under_a_paid_paypal_order_is_flagged(self):
        paid = pp_order(self.total, self.number, status='COMPLETED')
        self.assertEqual(self.confirm(self.oid, 'PP-TEST-1', paid).status_code, 200)
        self.assertEqual(self.hook(paid, 'CAP-TEST-1').json()['outcome'], 'already_paid')
        twice = pp_order(self.total, self.number, status='COMPLETED', captures=[
            {'id': 'CAP-TEST-1', 'status': 'COMPLETED',
             'amount': {'value': self.total, 'currency_code': 'USD'}},
            {'id': 'CAP-TEST-2', 'status': 'COMPLETED',
             'amount': {'value': '7.00', 'currency_code': 'USD'}}])
        mail.outbox.clear()
        out = self.hook(twice, 'CAP-TEST-2')
        self.assertEqual(out.json()['outcome'], 'duplicate')
        order = self.order(self.oid)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)
        extra = OrderPayment.objects.get(transaction_id='CAP-TEST-2')
        self.assertEqual(extra.transaction_amount, 7)
        self.assertEqual(len(mail.outbox), 1)
        # replay of the same event is harmless
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)
        self.hook(twice, 'CAP-TEST-2')
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)

    def test_unknown_capture_that_paypal_does_not_list_is_not_recorded(self):
        paid = pp_order(self.total, self.number, status='COMPLETED')
        self.confirm(self.oid, 'PP-TEST-1', paid)
        out = self.hook(paid, 'CAP-GHOST')
        # not (yet) listed by PayPal -> retryable (503) so PayPal redelivers
        self.assertEqual(out.status_code, 503)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)


# 15 ─ malformed provider shapes ───────────────────────────────────────────────
@override_settings(ADMINS=[('t', 'ops@example.com')])
class MalformedShapeTests(Base):
    def _completed(self):
        return pp_order(self.total, self.number, status='COMPLETED')

    def test_malformed_variants_never_raise(self):
        variants = []
        for key, value in (('payer', 'bad'), ('payer', ['x']), ('payer', {'email_address': 5})):
            order = self._completed()
            order[key] = value
            variants.append(order)
        for value in ('bad', ['x'], 7):
            order = self._completed()
            order['purchase_units'][0]['payee'] = value
            variants.append(order)
        for caps in (['junk'], [None], [{'status': ['x']}], [{'status': 'PENDING'}, 5],
                     [{'status': 'COMPLETED', 'id': {'a': 1},
                       'amount': {'value': self.total, 'currency_code': 'USD'}}],
                     [{'status': 'COMPLETED', 'id': 'C1', 'amount': 'x'}], 'junk'):
            order = self._completed()
            order['purchase_units'][0]['payments']['captures'] = caps
            variants.append(order)
        for payments_value in ('junk', ['x'], None):
            order = self._completed()
            order['purchase_units'][0]['payments'] = payments_value
            variants.append(order)
        order = self._completed()
        order['status'] = ['COMPLETED']
        variants.append(order)
        for paypal in variants:
            res = self.confirm(self.oid, 'PP-TEST-1', paypal)
            self.assertIn(res.status_code, (200, 202, 400), (paypal, res.content))
        self.assertTrue(self.order(self.oid).payment_status in ('UNPAID', 'PAID'))

    def test_attach_with_malformed_status_or_unit_is_a_controlled_failure(self):
        attempt, _ = self.begin(self.oid)
        for mutate in (lambda o: o.update(status=['CREATED']),
                       lambda o: o['purchase_units'][0].update(amount='5.00'),
                       lambda o: o.update(purchase_units='x'),
                       lambda o: o['purchase_units'][0].update(custom_id={'a': 1})):
            paypal = pp_order(self.total, self.number)
            mutate(paypal)
            res = self.attach(self.oid, attempt, paypal=paypal)
            self.assertIn(res.status_code, (400, 409), res.content)
        self.assertEqual(self.order(self.oid).paypal_order_id, '')

    @override_settings(PAYPAL_WEBHOOK_ID='WH-ID')
    def test_webhook_with_non_object_resource_is_ignored(self):
        for resource in ('x', ['y'], {'supplementary_data': 'z'},
                         {'custom_id': {'a': 1}, 'supplementary_data': {'related_ids': 'q'}}):
            event = {'id': 'W', 'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': resource}
            with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True):
                res = self.guest_client().post('/api/order/paypal_webhook', event, format='json')
            self.assertEqual(res.status_code, 200, resource)
