"""Regression tests for the round-5 review of the PayPal hardening (R5-1..R5-4)."""
import io
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings

from Order.models import OrderPayment
from Order.paypal_testkit import FETCH, pp_order
from Order.test_paypal_review_fixes import Base
from Order.test_paypal_round3 import cap


def completed_without_captures(total, number, shape, **kw):
    paypal = pp_order(total, number, status='COMPLETED', captures=[], **kw)
    unit = paypal['purchase_units'][0]
    if shape == 'empty_payments':
        unit['payments'] = {}
    elif shape == 'absent_payments':
        unit.pop('payments')
    return paypal


@override_settings(PAYPAL_WEBHOOK_ID='WH-ID', ADMINS=[('t', 'ops@example.com')])
class HookBase(Base):
    def setUp(self):
        super().setUp()
        cache.clear()

    def hook(self, paypal, pid='PP-TEST-1', capture_id='CAP-TEST-1', event_id='WH-9',
             reference=True, resource_extra=None):
        resource = {'id': capture_id,
                    'supplementary_data': {'related_ids': {'order_id': pid}}}
        if reference is True:
            resource['custom_id'] = self.number
        elif reference:
            resource['custom_id'] = reference
        if pid is None:
            resource['supplementary_data'] = {}
        event = {'id': event_id, 'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': resource}
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal), \
                self.captureOnCommitCallbacks(execute=True):
            return self.guest_client().post('/api/order/paypal_webhook', event, format='json')

    def alerts(self):
        return [m for m in mail.outbox if 'needs investigation' in m.subject]


class MissingCaptureInformationTests(HookBase):
    SHAPES = ('empty_list', 'empty_payments', 'absent_payments')

    def test_first_payment_missing_captures_is_retryable_then_settles_once(self):
        for shape in self.SHAPES:
            with self.subTest(shape):
                out = self.hook(completed_without_captures(self.total, self.number, shape))
                self.assertEqual(out.status_code, 503)
                self.assertFalse(OrderPayment.objects.filter(order_id=self.oid).exists())
        done = pp_order(self.total, self.number, status='COMPLETED')
        self.assertEqual(self.hook(done).status_code, 200)
        self.assertEqual(self.hook(done).status_code, 200)       # redelivery: idempotent
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        self.assertEqual(self.order(self.oid).payment_status, 'PAID')
        self.assertEqual(self.alerts(), [])

    def test_alternate_provider_order_missing_captures_is_retryable_and_recorded_once(self):
        first = pp_order(self.total, self.number, status='COMPLETED')
        self.assertEqual(self.hook(first).status_code, 200)
        for shape in self.SHAPES:
            with self.subTest(shape):
                lagging = completed_without_captures(self.total, self.number, shape,
                                                     pid='PP-TEST-2')
                self.assertEqual(self.hook(lagging, 'PP-TEST-2', 'CAP-P2').status_code, 503)
                self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        later = pp_order(self.total, self.number, pid='PP-TEST-2', status='COMPLETED',
                         capture_id='CAP-P2')
        self.assertEqual(self.hook(later, 'PP-TEST-2', 'CAP-P2').status_code, 200)
        self.hook(later, 'PP-TEST-2', 'CAP-P2')
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)

    @override_settings(PAYPAL_MERCHANT_ID='M-1')
    def test_missing_captures_on_a_foreign_merchant_stays_permanent_and_alerts(self):
        paypal = completed_without_captures(self.total, self.number, 'empty_list',
                                            merchant='M-OTHER')
        self.assertEqual(self.hook(paypal).status_code, 200)
        self.assertEqual(len(self.alerts()), 1)


class SettledAttemptBeginTests(Base):
    def test_same_attempt_after_paid_settlement_is_409_paid(self):
        attempt = self.attached()
        done = pp_order(self.total, self.number, status='COMPLETED')
        self.assertEqual(self.confirm(self.oid, 'PP-TEST-1', done).status_code, 200)
        _, res = self.begin(self.oid, attempt)
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data['code'], 'order_not_payable')
        self.assertEqual(res.data['payment_state'], 'paid')

    def test_same_attempt_after_review_settlement_is_409_received(self):
        attempt = self.attached()
        wrong = pp_order(self.total, self.number, status='COMPLETED', capture_value='1.00')
        self.confirm(self.oid, 'PP-TEST-1', wrong)
        self.assertTrue(OrderPayment.objects.filter(order_id=self.oid).exists())
        _, res = self.begin(self.oid, attempt)
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data['code'], 'order_not_payable')
        self.assertEqual(res.data['payment_state'], 'received')


class UnmatchedEventAlertTests(HookBase):
    def test_unbound_event_alerts_once_and_marks_nothing_paid(self):
        for _ in range(2):
            out = self.hook(pp_order(self.total, self.number, status='COMPLETED'), reference=False)
            self.assertEqual(out.status_code, 200)
        self.assertEqual(self.order(self.oid).payment_status, 'UNPAID')
        self.assertEqual(len(self.alerts()), 1)          # deduplicated across redeliveries
        body = self.alerts()[0].body
        for text in ('WH-9', 'PP-TEST-1', 'CAP-TEST-1', 'unbound'):
            self.assertIn(text, body)

    def test_unknown_order_alerts(self):
        out = self.hook(pp_order(self.total, 'ELW-NOPE', status='COMPLETED'), reference='ELW-NOPE')
        self.assertEqual(out.status_code, 200)
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn('ELW-NOPE', self.alerts()[0].body)
        self.assertEqual(self.order(self.oid).payment_status, 'UNPAID')

    @override_settings(PAYPAL_MERCHANT_ID='M-1')
    def test_wrong_merchant_alerts(self):
        out = self.hook(pp_order(self.total, self.number, status='COMPLETED', merchant='M-OTHER'))
        self.assertEqual(out.status_code, 200)
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn('not made to this store', self.alerts()[0].body)
        self.assertFalse(OrderPayment.objects.exists())

    def test_contradictory_binding_alerts(self):
        other = pp_order(self.total, self.number, status='COMPLETED',
                         custom_id='SOMEONE-ELSE', invoice_id=False)
        self.assertEqual(self.hook(other).status_code, 200)
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn('different order', self.alerts()[0].body)
        self.assertEqual(self.order(self.oid).payment_status, 'UNPAID')

    def test_normal_settlement_sends_no_unmatched_alert(self):
        self.hook(pp_order(self.total, self.number, status='COMPLETED'))
        self.assertEqual(self.alerts(), [])


class TerminalStateTests(HookBase):
    def completed_with(self, status):
        return pp_order(self.total, self.number, status='COMPLETED',
                        captures=[cap('CAP-TEST-1', self.total, status)])

    def test_terminal_capture_states_alert_and_are_acknowledged(self):
        for n, status in enumerate(('REFUNDED', 'DECLINED', 'FAILED')):
            with self.subTest(status):
                out = self.hook(self.completed_with(status), event_id='WH-T%d' % n)
                self.assertEqual(out.status_code, 200)
        self.assertEqual(len(self.alerts()), 3)
        self.assertFalse(OrderPayment.objects.exists())
        self.assertNotIn('not completed yet', ' '.join(m.body for m in self.alerts()))

    def test_terminal_state_is_not_labelled_pending(self):
        from Order import payments
        check = payments.inspect_paypal_order(
            self.completed_with('REFUNDED'), self.total, self.number, True, 'PP-TEST-1')
        self.assertTrue(check.terminal)
        self.assertFalse(check.retryable)
        self.assertFalse(check.capture_pending)

    def test_pending_stays_retryable(self):
        self.assertEqual(self.hook(self.completed_with('PENDING')).status_code, 503)
        self.assertEqual(self.alerts(), [])

    def test_unknown_capture_state_is_conservative_but_not_pending(self):
        from Order import payments
        paypal = self.completed_with('WEIRD_NEW_STATE')
        check = payments.inspect_paypal_order(paypal, self.total, self.number, True, 'PP-TEST-1')
        self.assertFalse(check.ok)
        self.assertFalse(check.capture_pending)
        self.assertFalse(check.retryable)
        self.assertNotIn('not completed yet', check.error)
        self.assertEqual(self.hook(paypal).status_code, 200)
        self.assertEqual(len(self.alerts()), 1)
        self.assertFalse(OrderPayment.objects.exists())

    def test_voided_provider_order_is_terminal_and_alerts(self):
        out = self.hook(pp_order(self.total, self.number, status='VOIDED'))
        self.assertEqual(out.status_code, 200)
        self.assertEqual(len(self.alerts()), 1)

    def test_reconcile_reports_terminal_capture_not_pending(self):
        self.attached()
        text = self.run_cmd('reconcile_paypal_orders', self.completed_with('REFUNDED'), '--apply')
        self.assertIn('PAYPAL-TERMINAL', text)
        self.assertNotIn('CAPTURE-PENDING', text)


class MixedCaptureStatusTests(HookBase):
    """R6-1: a COMPLETED capture next to any non-COMPLETED sibling is never a normal payment."""

    def paypal(self, sibling_status):
        return pp_order(self.total, self.number, status='COMPLETED', captures=[
            cap('CAP-TEST-1', self.total), cap('CAP-SIB', '20.00', sibling_status)])

    def test_siblings_in_any_state_go_to_review_with_full_evidence(self):
        for n, status in enumerate(('PARTIALLY_REFUNDED', 'REFUNDED', 'NEW_PROVIDER_STATE',
                                    'PENDING', 'DECLINED')):
            with self.subTest(status):
                from Order import payments
                check = payments.inspect_paypal_order(
                    self.paypal(status), self.total, self.number, True, 'PP-TEST-1')
                self.assertFalse(check.ok)
                self.assertTrue(check.mismatch)
                self.assertIn(status, check.error)
                ids = {c['id']: c for c in check.captures}
                self.assertEqual(ids['CAP-SIB']['status'], status)
                self.assertIn('CAP-TEST-1', ids)

    def test_browser_confirm_records_and_flags_instead_of_paying(self):
        self.attached()
        self.confirm(self.oid, 'PP-TEST-1', self.paypal('PARTIALLY_REFUNDED'))
        order = self.order(self.oid)
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)
        payment = OrderPayment.objects.get(order_id=self.oid)
        self.assertIn('CAP-SIB', str(payment.payment_response))
        self.assertIn('PARTIALLY_REFUNDED', str(payment.payment_response))

    def test_webhook_records_and_flags_instead_of_paying(self):
        out = self.hook(self.paypal('REFUNDED'))
        self.assertEqual(out.status_code, 200)
        order = self.order(self.oid)
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)

    def test_exact_single_capture_still_pays(self):
        self.assertEqual(self.hook(pp_order(self.total, self.number, status='COMPLETED'))
                         .status_code, 200)
        order = self.order(self.oid)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertFalse(order.needs_review)


def smtp_down(*args, fail_silently=False, **kwargs):
    """Like a real mail backend: errors are swallowed only when fail_silently is set (so the
    logging AdminEmailHandler, which is fail-silent, is unaffected)."""
    if not fail_silently:
        raise OSError('smtp down')


class AlertDeliveryTests(HookBase):
    """R6-2: an unmatched payment is only acknowledged once staff really were told."""

    def unbound(self):
        return self.hook(pp_order(self.total, self.number, status='COMPLETED'), reference=False)

    def test_delivery_failure_releases_reservation_and_asks_for_redelivery(self):
        with mock.patch('django.core.mail.mail_admins', side_effect=smtp_down):
            self.assertEqual(self.unbound().status_code, 503)
            self.assertEqual(self.unbound().status_code, 503)     # not suppressed by a dedupe key
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.unbound().status_code, 200)          # provider back: redelivery
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.unbound().status_code, 200)          # now deduplicated
        self.assertEqual(len(self.alerts()), 1)

    @override_settings(ADMINS=[])
    def test_no_recipients_is_retryable_and_not_reserved(self):
        self.assertEqual(self.unbound().status_code, 503)
        with override_settings(ADMINS=[('t', 'ops@example.com')]):
            self.assertEqual(self.unbound().status_code, 200)
            self.assertEqual(len(self.alerts()), 1)

    def test_unknown_order_and_permanent_rejection_also_retry_on_failure(self):
        with mock.patch('django.core.mail.mail_admins', side_effect=smtp_down):
            out = self.hook(pp_order(self.total, 'ELW-NOPE', status='COMPLETED'),
                            reference='ELW-NOPE')
            self.assertEqual(out.status_code, 503)

    def test_deploy_check_flags_missing_staff_recipients(self):
        from Order.checks import paypal_deploy_checks
        with override_settings(ADMINS=[]):
            self.assertIn('order.E003', [m.id for m in paypal_deploy_checks(None)])
        with override_settings(ADMINS=[('t', 'ops@example.com')]):
            self.assertNotIn('order.E003', [m.id for m in paypal_deploy_checks(None)])


class AdditionalCaptureStateTests(HookBase):
    """R6-3: C1 settled, then an event for C2 in each provider state."""

    def setUp(self):
        super().setUp()
        self.assertEqual(self.hook(pp_order(self.total, self.number, status='COMPLETED'))
                         .status_code, 200)

    def second(self, status):
        return pp_order(self.total, self.number, status='COMPLETED', captures=[
            cap('CAP-TEST-1', self.total), cap('CAP-TEST-2', '5.00', status)])

    def test_pending_retries(self):
        self.assertEqual(self.hook(self.second('PENDING'), capture_id='CAP-TEST-2')
                         .status_code, 503)
        self.assertEqual(self.alerts(), [])

    def test_missing_retries(self):
        paypal = pp_order(self.total, self.number, status='COMPLETED')
        self.assertEqual(self.hook(paypal, capture_id='CAP-TEST-2').status_code, 503)
        self.assertEqual(self.alerts(), [])

    def test_completed_is_recorded_as_duplicate_for_review(self):
        self.assertEqual(self.hook(self.second('COMPLETED'), capture_id='CAP-TEST-2')
                         .status_code, 200)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 2)
        self.assertTrue(self.order(self.oid).needs_review)

    def test_terminal_states_are_acknowledged_and_alert_staff(self):
        for n, status in enumerate(('REFUNDED', 'PARTIALLY_REFUNDED', 'DECLINED', 'FAILED')):
            with self.subTest(status):
                out = self.hook(self.second(status), capture_id='CAP-TEST-2',
                                event_id='WH-X%d' % n)
                self.assertEqual(out.status_code, 200)
        self.assertEqual(len(self.alerts()), 4)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)

    def test_unknown_state_alerts_not_retries(self):
        out = self.hook(self.second('WEIRD_NEW_STATE'), capture_id='CAP-TEST-2')
        self.assertEqual(out.status_code, 200)
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn('unrecognised', self.alerts()[0].body)
