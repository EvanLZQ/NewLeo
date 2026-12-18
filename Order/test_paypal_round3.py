"""Regression tests for the round-3 review of the PayPal hardening (R3-2)."""
from unittest import mock

from django.core import mail
from django.test import override_settings

from Order.models import OrderPayment
from Order.paypal_testkit import FETCH, pp_order
from Order.test_paypal_review_fixes import Base
from Order.test_paypal_round2 import TWO


def cap(cid, value, status='COMPLETED'):
    return {'id': cid, 'status': status, 'amount': {'value': value, 'currency_code': 'USD'}}


@override_settings(PAYPAL_WEBHOOK_ID='WH-ID', ADMINS=[('t', 'ops@example.com')])
class WebhookOwnCaptureTests(Base):
    def hook(self, paypal, capture_id='CAP-TEST-2'):
        event = {'id': 'WH-9', 'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': {
            'id': capture_id, 'custom_id': self.number,
            'supplementary_data': {'related_ids': {'order_id': 'PP-TEST-1'}}}}
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal), \
                self.captureOnCommitCallbacks(execute=True):
            return self.guest_client().post('/api/order/paypal_webhook', event, format='json')

    def _only_a(self, value=None):
        return pp_order(self.total, self.number, status='COMPLETED',
                        captures=[cap('CAP-TEST-1', value or self.total)])

    def test_exact_a_visible_b_missing_before_any_payment_is_retryable(self):
        out = self.hook(self._only_a())                    # B's webhook, only A listed
        self.assertEqual(out.status_code, 503)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)  # A recorded
        self.assertEqual(self.order(self.oid).payment_status, 'PAID')
        mail.outbox.clear()
        out = self.hook(TWO(self.total, self.number))      # redelivery, B visible
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.json()['outcome'], 'duplicate')
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)
        self.assertTrue(self.order(self.oid).needs_review)

    def test_mismatched_a_visible_b_missing_is_retryable_and_reconcile_records_b(self):
        wrong = self._only_a('50.00')
        self.assertEqual(self.hook(wrong).status_code, 503)
        order = self.order(self.oid)
        self.assertEqual(order.payment_status, 'PROCESSING')
        self.assertTrue(order.needs_review)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        both = pp_order(self.total, self.number, status='COMPLETED',
                        captures=[cap('CAP-TEST-1', '50.00'), cap('CAP-TEST-2', '7.00')])
        out = self.run_cmd('reconcile_paypal_orders', both, '--apply')
        self.assertIn('EXTRA-CAPTURE', out)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)
        out = self.run_cmd('reconcile_paypal_orders', both, '--apply')   # idempotent
        self.assertNotIn('-> duplicate', out)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)

    def test_b_visible_in_the_first_lookup_is_acknowledged(self):
        both = pp_order(self.total, self.number, status='COMPLETED',
                        captures=[cap('CAP-TEST-1', '50.00'), cap('CAP-TEST-2', '7.00')])
        self.assertEqual(self.hook(both).status_code, 200)   # mismatch recorded with both ids
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
