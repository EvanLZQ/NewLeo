"""Regression tests for the round-4 review of the PayPal hardening (R4-1..R4-3)."""
import io
from unittest import mock

from django.core.management import call_command
from django.test import override_settings

from Order.models import OrderPayment
from Order.paypal_testkit import FETCH, pp_order
from Order.test_paypal_review_fixes import Base
from Order.test_paypal_round3 import cap


@override_settings(PAYPAL_WEBHOOK_ID='WH-ID', ADMINS=[('t', 'ops@example.com')])
class WebhookProviderLagTests(Base):
    def hook(self, paypal, pid='PP-TEST-1', capture_id='CAP-TEST-1'):
        event = {'id': 'WH-9', 'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': {
            'id': capture_id, 'custom_id': self.number,
            'supplementary_data': {'related_ids': {'order_id': pid}}}}
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal), \
                self.captureOnCommitCallbacks(execute=True):
            return self.guest_client().post('/api/order/paypal_webhook', event, format='json')

    def test_first_payment_provider_order_not_completed_is_retryable(self):
        out = self.hook(pp_order(self.total, self.number, status='APPROVED'))
        self.assertEqual(out.status_code, 503)
        self.assertFalse(OrderPayment.objects.filter(order_id=self.oid).exists())
        done = pp_order(self.total, self.number, status='COMPLETED')
        self.assertEqual(self.hook(done).status_code, 200)       # redelivery settles
        self.assertEqual(self.order(self.oid).payment_status, 'PAID')

    def test_first_payment_capture_pending_is_retryable(self):
        pending = pp_order(self.total, self.number, status='COMPLETED',
                           captures=[cap('CAP-TEST-1', self.total, 'PENDING')])
        self.assertEqual(self.hook(pending).status_code, 503)
        self.assertFalse(OrderPayment.objects.filter(order_id=self.oid).exists())

    def test_second_paypal_order_not_completed_is_retryable_and_not_lost(self):
        first = pp_order(self.total, self.number, status='COMPLETED')
        self.assertEqual(self.hook(first).status_code, 200)
        lagging = pp_order(self.total, self.number, pid='PP-TEST-2', status='APPROVED')
        self.assertEqual(self.hook(lagging, 'PP-TEST-2', 'CAP-P2').status_code, 503)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        later = pp_order(self.total, self.number, pid='PP-TEST-2', status='COMPLETED',
                         capture_id='CAP-P2')
        out = self.hook(later, 'PP-TEST-2', 'CAP-P2')
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.json()['outcome'], 'duplicate')
        self.assertTrue(self.order(self.oid).needs_review)

    def test_second_paypal_order_capture_pending_is_retryable(self):
        self.assertEqual(self.hook(pp_order(self.total, self.number,
                                            status='COMPLETED')).status_code, 200)
        pending = pp_order(self.total, self.number, pid='PP-TEST-2', status='COMPLETED',
                           captures=[cap('CAP-P2', self.total, 'PENDING')])
        self.assertEqual(self.hook(pending, 'PP-TEST-2', 'CAP-P2').status_code, 503)

    @override_settings(PAYPAL_MERCHANT_ID='M-1')
    def test_wrong_merchant_is_still_a_permanent_ack(self):
        wrong = pp_order(self.total, self.number, status='APPROVED', merchant='M-OTHER')
        out = self.hook(wrong)
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.json()['outcome'], 'rejected')

    def test_wrong_binding_is_still_a_permanent_ack(self):
        other = pp_order(self.total, self.number, status='APPROVED',
                         custom_id='SOMEONE-ELSE', invoice_id=False)
        self.assertEqual(self.hook(other).status_code, 200)


@override_settings(PAYPAL_WEBHOOK_ID='WH-ID', ADMINS=[('t', 'ops@example.com')])
class AlternateProviderOrderReconcileTests(Base):
    def settle_hook(self, paypal, pid, capture_id):
        event = {'id': 'WH-9', 'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': {
            'id': capture_id, 'custom_id': self.number,
            'supplementary_data': {'related_ids': {'order_id': pid}}}}
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal), \
                self.captureOnCommitCallbacks(execute=True):
            return self.guest_client().post('/api/order/paypal_webhook', event, format='json')

    def test_extra_capture_under_a_recorded_second_paypal_order_is_found(self):
        p1 = pp_order(self.total, self.number, status='COMPLETED')
        p2 = pp_order(self.total, self.number, pid='PP-TEST-2', status='COMPLETED',
                      capture_id='CAP-P2A')
        self.assertEqual(self.settle_hook(p1, 'PP-TEST-1', 'CAP-TEST-1').status_code, 200)
        self.assertEqual(self.settle_hook(p2, 'PP-TEST-2', 'CAP-P2A').status_code, 200)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)
        self.assertEqual(self.order(self.oid).paypal_order_id, 'PP-TEST-1')  # attachment kept

        p2_later = pp_order(self.total, self.number, pid='PP-TEST-2', status='COMPLETED',
                            captures=[cap('CAP-P2A', self.total), cap('CAP-P2B', '5.00')])
        by_id = {'PP-TEST-1': p1, 'PP-TEST-2': p2_later}
        out = io.StringIO()
        with mock.patch(FETCH, side_effect=lambda pid: by_id[pid]), \
                self.captureOnCommitCallbacks(execute=True):
            call_command('reconcile_paypal_orders', '--apply', stdout=out)
        self.assertIn('CAP-P2B of PP-TEST-2', out.getvalue())
        self.assertEqual(OrderPayment.objects.filter(
            order_id=self.oid, transaction_id='CAP-P2B').count(), 1)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 3)
        with mock.patch(FETCH, side_effect=lambda pid: by_id[pid]), \
                self.captureOnCommitCallbacks(execute=True):
            call_command('reconcile_paypal_orders', '--apply', stdout=io.StringIO())
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 3)  # idempotent


class MultiCaptureEvidenceTests(Base):
    def _settle_direct(self, captures):
        from Order import payments
        paypal = pp_order(self.total, self.number, status='COMPLETED', captures=captures)
        with mock.patch(FETCH, return_value=paypal):
            return payments.settle_order_payment({'pk': self.oid}, 'PP-TEST-1', source='browser')

    def test_same_currency_captures_keep_each_amount(self):
        result = self._settle_direct([cap('C1', '85.00'), cap('C2', '15.00')])
        self.assertEqual(result.outcome, 'review')
        payment = OrderPayment.objects.get(order_id=self.oid)
        self.assertEqual(payment.payment_response['captures'], [
            {'id': 'C1', 'amount': '85.00', 'currency': 'USD'},
            {'id': 'C2', 'amount': '15.00', 'currency': 'USD'}])
        self.assertEqual(payment.payment_response['capture_ids'], ['C1', 'C2'])

    def test_mixed_currency_captures_are_not_summed(self):
        eur = {'id': 'C2', 'status': 'COMPLETED', 'amount': {'value': '15.00', 'currency_code': 'EUR'}}
        result = self._settle_direct([cap('C1', '85.00'), eur])
        self.assertEqual(result.outcome, 'review')
        payment = OrderPayment.objects.get(order_id=self.oid)
        self.assertEqual(payment.currency, 'MIXED')
        self.assertEqual(payment.transaction_amount, 0)
        self.assertEqual(payment.payment_response['captures'], [
            {'id': 'C1', 'amount': '85.00', 'currency': 'USD'},
            {'id': 'C2', 'amount': '15.00', 'currency': 'EUR'}])
        self.assertIn('several currencies', self.order(self.oid).review_note)

    def test_single_capture_records_one_entry(self):
        result = self._settle_direct([cap('C1', self.total)])
        self.assertEqual(result.outcome, 'paid')
        payment = OrderPayment.objects.get(order_id=self.oid)
        self.assertEqual(payment.payment_response['captures'],
                         [{'id': 'C1', 'amount': str(self.total), 'currency': 'USD'}])
