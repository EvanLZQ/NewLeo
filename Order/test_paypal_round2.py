"""Regression tests for the round-2 review of the PayPal hardening (R2-1, 2, 8, 9)."""
import io
from unittest import mock

from django.core import mail
from django.core.management import CommandError, call_command
from django.test import override_settings

from Order.models import OrderInfo, OrderPayment
from Order.paypal_testkit import FETCH, pp_order
from Order.test_paypal_review_fixes import Base, ago

TWO = lambda total, number: pp_order(total, number, status='COMPLETED', captures=[  # noqa: E731
    {'id': 'CAP-TEST-1', 'status': 'COMPLETED', 'amount': {'value': total, 'currency_code': 'USD'}},
    {'id': 'CAP-TEST-2', 'status': 'COMPLETED', 'amount': {'value': '7.00', 'currency_code': 'USD'}}])


@override_settings(PAYPAL_WEBHOOK_ID='WH-ID', ADMINS=[('t', 'ops@example.com')])
class DelayedAdditionalCaptureTests(Base):
    def hook(self, paypal, capture_id='CAP-TEST-2'):
        event = {'id': 'WH-9', 'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': {
            'id': capture_id, 'custom_id': self.number,
            'supplementary_data': {'related_ids': {'order_id': 'PP-TEST-1'}}}}
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal), \
                self.captureOnCommitCallbacks(execute=True):
            return self.guest_client().post('/api/order/paypal_webhook', event, format='json')

    def pay(self):
        paid = pp_order(self.total, self.number, status='COMPLETED')
        self.assertEqual(self.confirm(self.oid, 'PP-TEST-1', paid).status_code, 200)
        return paid

    def test_capture_not_yet_listed_is_retryable_then_recorded_once(self):
        paid = self.pay()
        self.assertEqual(self.hook(paid).status_code, 503)      # PayPal will redeliver
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        mail.outbox.clear()
        out = self.hook(TWO(self.total, self.number))             # redelivery, now visible
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.json()['outcome'], 'duplicate')
        self.assertTrue(self.order(self.oid).needs_review)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)
        self.assertEqual(len(mail.outbox), 1)
        # a genuine replay of the now-recorded capture is harmless
        out = self.hook(TWO(self.total, self.number))
        self.assertEqual(out.status_code, 200)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)
        self.assertEqual(len(mail.outbox), 1)

    def test_listed_but_pending_capture_is_retryable(self):
        paid = self.pay()
        pending = pp_order(self.total, self.number, status='COMPLETED', captures=[
            {'id': 'CAP-TEST-1', 'status': 'COMPLETED',
             'amount': {'value': self.total, 'currency_code': 'USD'}},
            {'id': 'CAP-TEST-2', 'status': 'PENDING',
             'amount': {'value': '7.00', 'currency_code': 'USD'}}])
        self.assertEqual(self.hook(pending).status_code, 503)
        self.assertEqual(paid['status'], 'COMPLETED')

    def test_replay_of_recorded_first_capture_is_harmless(self):
        paid = self.pay()
        out = self.hook(paid, 'CAP-TEST-1')
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.json()['outcome'], 'already_paid')
        self.assertFalse(self.order(self.oid).needs_review)

    def test_reconcile_finds_an_additional_capture_on_a_paid_order(self):
        self.pay()
        mail.outbox.clear()
        dry = self.run_cmd('reconcile_paypal_orders', TWO(self.total, self.number))
        self.assertIn('EXTRA-CAPTURE', dry)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        out = self.run_cmd('reconcile_paypal_orders', TWO(self.total, self.number), '--apply')
        self.assertIn('EXTRA-CAPTURE', out)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)
        order = self.order(self.oid)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)
        self.assertEqual(len(mail.outbox), 1)
        # idempotent
        out = self.run_cmd('reconcile_paypal_orders', TWO(self.total, self.number), '--apply')
        self.assertNotIn('EXTRA-CAPTURE', out)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)
        self.assertEqual(len(mail.outbox), 1)

    def test_reconcile_leaves_a_normal_paid_order_alone(self):
        paid = self.pay()
        out = self.run_cmd('reconcile_paypal_orders', paid, '--apply')
        self.assertNotIn('EXTRA-CAPTURE', out)
        self.assertFalse(self.order(self.oid).needs_review)


@override_settings(ADMINS=[('t', 'ops@example.com')])
class UnresolvedEscalationTests(Base):
    def escalates(self, paypal, expect_kind):
        self.attached()
        self.age(hours=30)
        out = self.run_cmd('reconcile_paypal_orders', paypal, '--apply')
        self.assertIn(expect_kind, out)
        self.assertIn('ESCALATED-24H', out)
        order = self.order(self.oid)
        self.assertTrue(order.needs_review)
        self.assertEqual(order.payment_status, 'UNPAID')
        self.assertFalse(OrderPayment.objects.filter(order=order).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('unresolved', mail.outbox[0].subject)

    def test_completed_but_unbound_escalates(self):
        self.escalates(pp_order(self.total, self.number, status='COMPLETED',
                                custom_id=False, invoice_id=False), 'CAPTURED-UNBOUND')

    def test_completed_but_unattributable_escalates(self):
        self.escalates(pp_order(self.total, self.number, status='COMPLETED',
                                custom_id='OTHER', invoice_id='OTHER'), 'CAPTURED-MISMATCH')

    def test_settlement_lookup_failure_after_inspection_escalates(self):
        self.attached()
        self.age(hours=30)
        calls = iter([pp_order(self.total, self.number, status='COMPLETED')])
        out = io.StringIO()
        with mock.patch(FETCH, side_effect=lambda *_: next(calls, None)), \
                self.captureOnCommitCallbacks(execute=True):
            call_command('reconcile_paypal_orders', '--apply', '--paid-hours', '0', stdout=out)
        self.assertIn('ESCALATED-24H', out.getvalue())
        self.assertTrue(self.order(self.oid).needs_review)

    def test_young_unbound_order_is_not_escalated(self):
        self.attached()
        out = self.run_cmd('reconcile_paypal_orders', pp_order(
            self.total, self.number, status='COMPLETED', custom_id=False, invoice_id=False),
            '--apply')
        self.assertNotIn('ESCALATED-24H', out)
        self.assertFalse(self.order(self.oid).needs_review)


class LegacyAndArgumentTests(Base):
    def test_old_legacy_attached_order_is_still_reconciled(self):
        OrderInfo.objects.filter(pk=self.oid).update(
            paypal_checkout_version=None, paypal_order_id='PP-TEST-1',
            created_at=ago(days=4))
        out = self.run_cmd('reconcile_paypal_orders',
                           pp_order(self.total, self.number, status='COMPLETED'), '--apply')
        self.assertIn('CAPTURED-UNPAID', out)
        self.assertEqual(self.order(self.oid).payment_status, 'PAID')

    def test_old_unattached_ordinary_order_is_not_scanned(self):
        OrderInfo.objects.filter(pk=self.oid).update(created_at=ago(days=4))
        out = self.run_cmd('reconcile_paypal_orders', None)
        self.assertIn('nothing to check', out)

    def test_non_positive_limit_is_a_usage_error(self):
        for bad in ('0', '-3', 'x'):
            with self.assertRaises(CommandError):
                call_command('reconcile_paypal_orders', '--limit', bad, stdout=io.StringIO())


class NotPayableStateTests(Base):
    """R2-7: order_not_payable says whether money may exist."""

    def test_cancelled_order_reports_cancelled(self):
        OrderInfo.objects.filter(pk=self.oid).update(order_status='CANCELED')
        res = self.client.post('/api/order/begin_paypal_attempt', {
            'order_id': self.oid, 'attempt_id': '11111111-1111-4111-8111-111111111111'},
            format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'order_not_payable')
        self.assertEqual(res.data['payment_state'], 'cancelled')

    def test_paid_or_recorded_payment_is_never_reported_as_unpaid(self):
        self.attached()
        self.confirm(self.oid, 'PP-TEST-1', pp_order(
            self.total, self.number, status='COMPLETED', capture_value='1.00'))   # recorded, parked
        res = self.client.post('/api/order/begin_paypal_attempt', {
            'order_id': self.oid, 'attempt_id': '22222222-2222-4222-8222-222222222222'},
            format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'order_not_payable')
        self.assertEqual(res.data['payment_state'], 'received')
