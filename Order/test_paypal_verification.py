"""Exact amount / USD / binding verification at settlement, webhook and
reconciliation; wrong or duplicate payments go to staff review, never
auto-fulfilled and never dropped; single-use coupon race."""
import io
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.test import override_settings
from rest_framework.test import APIClient

from General.models import Coupon, CouponRedemption
from Order import payments
from Order.models import CompleteSet, OrderInfo, OrderPayment
from Order.paypal_testkit import FETCH, CheckoutBase, pp_order


class PureInspectionTests(CheckoutBase):
    """payments.inspect_paypal_order: pure judgement of a fetched order."""

    def inspect(self, paypal, total='92.12', **kw):
        return payments.inspect_paypal_order(
            paypal, Decimal(total), 'ELW-X', require_binding=kw.pop('require_binding', True),
            paypal_order_id=kw.pop('pid', 'PP-TEST-1'))

    def done(self, **kw):
        return pp_order('92.12', 'ELW-X', status='COMPLETED', **kw)

    def test_exact_usd_payment_is_ok(self):
        check = self.inspect(self.done())
        self.assertTrue(check.ok)
        self.assertEqual(check.amount, Decimal('92.12'))
        self.assertEqual(check.currency, 'USD')
        self.assertTrue(check.bound)

    def test_matrix(self):
        cases = {
            # name: (paypal, expect) expect = 'ok' | 'mismatch' | 'fail'
            'under': (self.done(capture_value='92.11'), 'mismatch'),
            'over': (self.done(capture_value='92.13'), 'mismatch'),
            'cad capture': (self.done(capture_currency='CAD'), 'mismatch'),
            'cad unit': (self.done(unit_currency='CAD'), 'mismatch'),
            'wrong unit amount': (self.done(unit_value='92.00'), 'mismatch'),
            'extra purchase unit': (self.done(extra_units=1), 'mismatch'),
            'two captures': (self.done(captures=[
                {'id': 'C1', 'status': 'COMPLETED', 'amount': {'value': '50.00', 'currency_code': 'USD'}},
                {'id': 'C2', 'status': 'COMPLETED', 'amount': {'value': '42.12', 'currency_code': 'USD'}},
            ]), 'mismatch'),
            'pending extra capture': (self.done(captures=[
                {'id': 'C1', 'status': 'COMPLETED', 'amount': {'value': '92.12', 'currency_code': 'USD'}},
                {'id': 'C2', 'status': 'PENDING', 'amount': {'value': '1.00', 'currency_code': 'USD'}},
            ]), 'mismatch'),
            'missing unit amount': ({**self.done(), 'purchase_units': [
                {'custom_id': 'ELW-X', 'payments': {'captures': []}}]}, 'fail'),
            'nan unit': (self.done(unit_value='NaN'), 'fail'),
            'infinity capture': (self.done(capture_value='Infinity'), 'fail'),
            'excess precision': (self.done(capture_value='92.121'), 'fail'),
            'missing capture amount': (self.done(captures=[{'id': 'C1', 'status': 'COMPLETED'}]),
                                       'fail'),
            'pending capture': (self.done(capture_status='PENDING'), 'fail'),
            'not completed': (pp_order('92.12', 'ELW-X', status='APPROVED'), 'fail'),
            'wrong paypal id': (self.done(pid='PP-OTHER'), 'fail'),
            'no binding': (self.done(custom_id=False, invoice_id=False), 'fail'),
            'wrong custom_id': (self.done(custom_id='ELW-Y'), 'fail'),
            'conflicting invoice_id': (self.done(invoice_id='ELW-Y'), 'fail'),
            'garbage': ({'status': 'COMPLETED'}, 'fail'),
            'no units': ({'id': 'PP-TEST-1', 'status': 'COMPLETED', 'purchase_units': []}, 'fail'),
            'not a dict': ('nope', 'fail'),
        }
        for name, (paypal, expect) in cases.items():
            check = self.inspect(paypal)
            got = 'ok' if check.ok else ('mismatch' if check.mismatch else 'fail')
            self.assertEqual(got, expect, '%s: %s' % (name, check.error))

    def test_mismatch_carries_actual_evidence(self):
        check = self.inspect(self.done(capture_value='100.00', capture_currency='CAD'))
        self.assertTrue(check.mismatch)
        self.assertEqual(check.amount, Decimal('100.00'))
        self.assertEqual(check.currency, 'CAD')
        self.assertEqual(check.capture_id, 'CAP-TEST-1')
        self.assertTrue(check.bound)

    @override_settings(PAYPAL_MERCHANT_ID='M-1')
    def test_wrong_merchant_is_not_attributable(self):
        check = self.inspect(self.done(merchant='M-2'))
        self.assertFalse(check.ok)
        self.assertFalse(check.mismatch)
        self.assertTrue(self.inspect(self.done(merchant='M-1')).ok)

    def test_unbound_accepted_only_when_binding_not_required(self):
        paypal = self.done(custom_id=False, invoice_id=False)
        self.assertFalse(self.inspect(paypal, require_binding=True).ok)
        self.assertTrue(self.inspect(paypal, require_binding=False).ok)

    def test_money_parser(self):
        self.assertEqual(payments.parse_money('129.95'), Decimal('129.95'))
        self.assertEqual(payments.parse_money('129.9'), Decimal('129.9'))
        self.assertEqual(payments.parse_money('130'), Decimal('130'))
        for bad in ('129.951', 'NaN', 'Infinity', '-1.00', '1e2', '', ' ', None, 129.95, True, '1,000.00'):
            self.assertIsNone(payments.parse_money(bad), bad)


class SettlementTests(CheckoutBase):
    def setUp(self):
        super().setUp()
        self.data = self.pending()
        self.oid = self.data['order_id']
        self.number = self.data['order_number']
        self.total = self.data['total_amount']

    def done(self, **kw):
        kw.setdefault('pid', 'PP-TEST-1')
        return pp_order(self.total, self.number, status='COMPLETED', **kw)

    def assertReview(self, res, code=None):
        self.assertEqual(res.status_code, 202, res.data)
        self.assertTrue(res.data['needs_review'])
        self.assertTrue(res.data['payment_received'])
        order = self.order(self.oid)
        self.assertTrue(order.needs_review)
        self.assertNotEqual(order.payment_status, 'PAID' if code != 'dup' else 'x')
        if code:
            self.assertIn('[%s]' % code, order.review_note)
        return order

    def test_exact_payment_marks_paid(self):
        res = self.confirm(self.oid, 'PP-TEST-1', self.done())
        self.assertEqual(res.status_code, 200, res.data)
        order = self.order(self.oid)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertFalse(order.needs_review)
        payment = OrderPayment.objects.get(order=order)
        self.assertEqual(payment.transaction_amount, Decimal(self.total))
        self.assertEqual(payment.currency, 'USD')
        self.assertEqual(len(mail.outbox), 1)

    def test_overpayment_goes_to_review_not_paid(self):
        res = self.confirm(self.oid, 'PP-TEST-1', self.done(capture_value='100.00', unit_value='100.00'))
        order = self.assertReview(res, 'payment_mismatch')
        self.assertEqual(order.payment_status, 'PROCESSING')
        payment = OrderPayment.objects.get(order=order)
        self.assertEqual(payment.transaction_amount, Decimal('100.00'))
        self.assertEqual(payment.payment_response['review']['codes'], ['payment_mismatch'])
        self.assertEqual(payment.payment_response['expected_amount'], self.total)
        self.assertEqual(len(mail.outbox), 0)         # no "order placed" mail

    def test_underpayment_goes_to_review(self):
        res = self.confirm(self.oid, 'PP-TEST-1', self.done(capture_value='1.00'))
        self.assertReview(res, 'payment_mismatch')

    def test_wrong_currency_is_recorded_as_that_currency_and_reviewed(self):
        res = self.confirm(self.oid, 'PP-TEST-1', self.done(capture_currency='CAD', unit_currency='CAD'))
        self.assertReview(res, 'payment_mismatch')
        payment = OrderPayment.objects.get(order_id=self.oid)
        self.assertEqual(payment.currency, 'CAD')

    def test_extra_captures_go_to_review(self):
        paypal = self.done(captures=[
            {'id': 'C1', 'status': 'COMPLETED', 'amount': {'value': self.total, 'currency_code': 'USD'}},
            {'id': 'C2', 'status': 'COMPLETED', 'amount': {'value': self.total, 'currency_code': 'USD'}},
        ])
        res = self.confirm(self.oid, 'PP-TEST-1', paypal)
        self.assertReview(res, 'payment_mismatch')

    def test_unattributable_payment_is_rejected_not_recorded(self):
        res = self.confirm(self.oid, 'PP-TEST-1', self.done(custom_id='ELW-OTHER', invoice_id=False))
        self.assertEqual(res.status_code, 400)
        self.assertFalse(OrderPayment.objects.filter(order_id=self.oid).exists())
        self.assertFalse(self.order(self.oid).needs_review)

    def test_paypal_unreachable_is_retryable_rejection(self):
        res = self.confirm(self.oid, 'PP-TEST-1', None)
        self.assertEqual(res.status_code, 400)
        self.assertFalse(OrderPayment.objects.filter(order_id=self.oid).exists())

    def test_confirm_is_idempotent(self):
        self.confirm(self.oid, 'PP-TEST-1', self.done())
        again = self.confirm(self.oid, 'PP-TEST-1', self.done())
        self.assertEqual(again.status_code, 200)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_review_is_idempotent_and_does_not_reverify(self):
        paypal = self.done(capture_value='100.00', unit_value='100.00')
        self.confirm(self.oid, 'PP-TEST-1', paypal)
        with mock.patch(FETCH) as fetch:
            again = self.client.post('/api/order/confirm_payment', {
                'order_id': self.oid, 'paypal_order_id': 'PP-TEST-1'}, format='json')
        fetch.assert_not_called()
        self.assertEqual(again.status_code, 202)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)

    def test_duplicate_second_capture_after_paid_is_flagged_not_repaid_or_dropped(self):
        self.confirm(self.oid, 'PP-TEST-1', self.done())
        second = self.confirm(self.oid, 'PP-TEST-2',
                              self.done(pid='PP-TEST-2', capture_id='CAP-TEST-2'))
        self.assertEqual(second.status_code, 202, second.data)
        self.assertTrue(second.data['duplicate_payment'])
        order = self.order(self.oid)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)
        self.assertIn('[duplicate_payment]', order.review_note)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)
        self.assertEqual(len(mail.outbox), 1)         # still one customer confirmation
        # And the duplicate is itself idempotent.
        third = self.confirm(self.oid, 'PP-TEST-2',
                             self.done(pid='PP-TEST-2', capture_id='CAP-TEST-2'))
        self.assertEqual(third.status_code, 202)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)

    def test_unverifiable_second_payment_for_a_paid_order_is_just_rejected(self):
        self.confirm(self.oid, 'PP-TEST-1', self.done())
        res = self.confirm(self.oid, 'PP-JUNK-9', None)
        self.assertEqual(res.status_code, 400)
        res = self.confirm(self.oid, 'PP-JUNK-9', {'id': 'PP-JUNK-9', 'status': 'CREATED'})
        self.assertEqual(res.status_code, 400)
        self.assertFalse(self.order(self.oid).needs_review)

    def test_same_capture_cannot_settle_two_orders(self):
        self.confirm(self.oid, 'PP-TEST-1', self.done())
        other = self.pending()
        res = self.confirm(other['order_id'], 'PP-TEST-1',
                           pp_order(other['total_amount'], other['order_number'], status='COMPLETED'))
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.order(other['order_id']).payment_status, 'UNPAID')

    def test_cancelled_order_with_captured_money_is_reviewed(self):
        OrderInfo.objects.filter(pk=self.oid).update(order_status='CANCELED')
        res = self.confirm(self.oid, 'PP-TEST-1', self.done())
        order = self.assertReview(res, 'order_integrity')

    def test_registered_attempt_paid_through_another_paypal_order_is_reviewed(self):
        attempt, _ = self.begin(self.oid)
        self.attach(self.oid, attempt, paypal=pp_order(self.total, self.number))
        res = self.confirm(self.oid, 'PP-DIFFERENT-9', self.done(pid='PP-DIFFERENT-9'))
        order = self.assertReview(res, 'paypal_order_changed')
        self.assertEqual(order.paypal_order_id, 'PP-TEST-1')     # attached id is not overwritten

    def test_registered_attempt_with_missing_id_recovers_a_verified_payment(self):
        self.begin(self.oid)
        res = self.confirm(self.oid, 'PP-TEST-1', self.done())
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.order(self.oid).payment_status, 'PAID')

    def test_attached_same_id_pays_normally(self):
        attempt, _ = self.begin(self.oid)
        self.attach(self.oid, attempt, paypal=pp_order(self.total, self.number))
        self.assertEqual(self.confirm(self.oid, 'PP-TEST-1', self.done()).status_code, 200)

    def test_order_review_is_visible_to_staff_log(self):
        with self.assertLogs('Order.payments', level='ERROR') as logs:
            self.confirm(self.oid, 'PP-TEST-1', self.done(capture_value='100.00', unit_value='100.00'))
        self.assertIn('PAYMENT NEEDS REVIEW', logs.output[0])

    def test_guest_overpayment_goes_to_review(self):
        guest = self.guest_client()
        first = self.guest_pending(guest)
        paypal = pp_order(first['total_amount'], first['order_number'], status='COMPLETED',
                          capture_value='999.00', unit_value='999.00')
        res = self.confirm(first['order_id'], 'PP-TEST-1', paypal, client=guest,
                           path='confirm_payment_guest')
        self.assertEqual(res.status_code, 202)
        self.assertTrue(self.order(first['order_id']).needs_review)
        self.assertEqual(self.order(first['order_id']).payment_status, 'PROCESSING')


@override_settings(PAYPAL_WEBHOOK_ID='WH-ID', ADMINS=[('t', 'ops@example.com')])
class WebhookMismatchTests(CheckoutBase):
    URL = '/api/order/paypal_webhook'

    def setUp(self):
        super().setUp()
        self.data = self.pending()
        self.oid, self.number, self.total = (
            self.data['order_id'], self.data['order_number'], self.data['total_amount'])

    def event(self, pid='PP-TEST-1'):
        return {'id': 'WH-1', 'event_type': 'PAYMENT.CAPTURE.COMPLETED', 'resource': {
            'custom_id': self.number,
            'supplementary_data': {'related_ids': {'order_id': pid}}}}

    def hook(self, paypal, pid='PP-TEST-1'):
        with mock.patch('Order.webhooks.verify_webhook_signature', return_value=True), \
                mock.patch(FETCH, return_value=paypal):
            return self.guest_client().post(self.URL, self.event(pid), format='json')

    def test_exact_payment_settles_once(self):
        paypal = pp_order(self.total, self.number, status='COMPLETED')
        out = self.hook(paypal)
        self.assertEqual(out.json()['outcome'], 'paid')
        self.assertEqual(self.hook(paypal).json()['outcome'], 'already_paid')
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_wrong_amount_is_reviewed_and_acknowledged(self):
        paypal = pp_order(self.total, self.number, status='COMPLETED', capture_value='1.00')
        out = self.hook(paypal)
        self.assertEqual(out.status_code, 200)
        self.assertEqual(out.json()['outcome'], 'review')
        order = self.order(self.oid)
        self.assertTrue(order.needs_review)
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.hook(paypal).json()['outcome'], 'review')   # replay harmless
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)

    def test_duplicate_capture_after_browser_paid_is_flagged(self):
        paid = pp_order(self.total, self.number, status='COMPLETED')
        with mock.patch(FETCH, return_value=paid):
            self.client.post('/api/order/confirm_payment',
                             {'order_id': self.oid, 'paypal_order_id': 'PP-TEST-1'}, format='json')
        other = pp_order(self.total, self.number, status='COMPLETED', pid='PP-TEST-2',
                         capture_id='CAP-TEST-2')
        out = self.hook(other, 'PP-TEST-2')
        self.assertEqual(out.json()['outcome'], 'duplicate')
        order = self.order(self.oid)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)
        self.assertEqual(len(mail.outbox), 1)

    def test_provider_outage_asks_paypal_to_retry(self):
        self.assertEqual(self.hook(None).status_code, 503)

    def test_other_orders_payment_is_not_attributed(self):
        paypal = pp_order(self.total, 'ELW-SOMEONE-ELSE', status='COMPLETED')
        out = self.hook(paypal)
        self.assertEqual(out.json()['outcome'], 'rejected')
        self.assertFalse(OrderPayment.objects.filter(order_id=self.oid).exists())


class ReconcileTests(CheckoutBase):
    def setUp(self):
        super().setUp()
        self.data = self.pending()
        self.oid, self.number, self.total = (
            self.data['order_id'], self.data['order_number'], self.data['total_amount'])

    def run_cmd(self, paypal, *args):
        out = io.StringIO()
        with mock.patch(FETCH, return_value=paypal):
            call_command('reconcile_paypal_orders', *args, stdout=out)
        return out.getvalue()

    def attached(self):
        attempt, _ = self.begin(self.oid)
        self.attach(self.oid, attempt, paypal=pp_order(self.total, self.number))
        return attempt

    def test_exact_capture_settled_only_with_apply(self):
        self.attached()
        paypal = pp_order(self.total, self.number, status='COMPLETED')
        self.assertIn('CAPTURED-UNPAID', self.run_cmd(paypal))
        self.assertEqual(self.order(self.oid).payment_status, 'UNPAID')
        out = self.run_cmd(paypal, '--apply')
        self.assertIn('-> paid', out)
        self.assertEqual(self.order(self.oid).payment_status, 'PAID')
        self.assertEqual(len(mail.outbox), 1)

    def test_captured_mismatch_is_recorded_and_flagged_with_apply(self):
        self.attached()
        paypal = pp_order(self.total, self.number, status='COMPLETED', capture_value='500.00')
        out = self.run_cmd(paypal)
        self.assertIn('CAPTURED-MISMATCH', out)
        self.assertFalse(OrderPayment.objects.filter(order_id=self.oid).exists())
        out = self.run_cmd(paypal, '--apply')
        self.assertIn('-> review', out)
        order = self.order(self.oid)
        self.assertTrue(order.needs_review)
        self.assertEqual(order.payment_status, 'PROCESSING')
        self.assertEqual(OrderPayment.objects.get(order=order).transaction_amount, Decimal('500.00'))

    def test_unattributable_capture_reported_never_applied(self):
        self.attached()
        paypal = pp_order(self.total, 'ELW-OTHER', status='COMPLETED')
        out = self.run_cmd(paypal, '--apply')
        self.assertIn('CAPTURED-MISMATCH', out)
        self.assertIn('not attributable', out)
        self.assertFalse(OrderPayment.objects.filter(order_id=self.oid).exists())

    def test_attempt_without_id_listed_after_30_minutes_only(self):
        self.begin(self.oid)
        self.assertNotIn('ATTEMPT-NO-ID', self.run_cmd(None))
        OrderInfo.objects.filter(pk=self.oid).update(
            paypal_attempt_started_at=self._ago(minutes=45))
        out = self.run_cmd(None)
        self.assertIn('ATTEMPT-NO-ID', out)
        self.assertNotIn('ESCALATED', out)
        self.assertEqual(self.order(self.oid).order_status, 'PROCESSING')

    def test_unresolved_attempt_escalates_after_24h_without_losing_protection(self):
        self.begin(self.oid)
        old = self._ago(hours=30)
        OrderInfo.objects.filter(pk=self.oid).update(
            paypal_attempt_started_at=old, created_at=old)
        out = self.run_cmd(None)
        self.assertIn('ESCALATED-24H', out)
        self.assertFalse(self.order(self.oid).needs_review)         # dry run: nothing changed
        out = self.run_cmd(None, '--apply')
        order = self.order(self.oid)
        self.assertTrue(order.needs_review)
        self.assertIn('[unresolved_attempt]', order.review_note)
        self.assertEqual(order.order_status, 'PROCESSING')
        self.assertEqual(len(mail.outbox), 0)   # ADMINS not configured in tests: no recipients
        self.assertIsNotNone(payments.cancellation_block_reason(order))

    def test_attached_unresolved_beyond_lookback_is_still_scanned(self):
        self.attached()
        old = self._ago(hours=200)
        OrderInfo.objects.filter(pk=self.oid).update(
            created_at=old, paypal_attempt_started_at=old)
        created = pp_order(self.total, self.number)       # CREATED, never approved
        out = self.run_cmd(created, '--apply')
        self.assertIn('ESCALATED-24H', out)
        self.assertTrue(self.order(self.oid).needs_review)

    def test_lookup_failure_reported(self):
        self.attached()
        self.assertIn('LOOKUP-FAILED', self.run_cmd(None))

    def test_cursor_batches(self):
        for _ in range(3):
            other = self.pending()
            attempt, _ = self.begin(other['order_id'])
            OrderInfo.objects.filter(pk=other['order_id']).update(
                paypal_attempt_started_at=self._ago(minutes=50))
        # One run walks every batch: with --limit 2 all three are still reported.
        out = self.run_cmd(None, '--limit', '2')
        self.assertEqual(out.count('ATTEMPT-NO-ID       '), 3)
        # --after-id still starts a manual scan later.
        first = OrderInfo.objects.filter(paypal_attempt_id__isnull=False).order_by('pk')[0]
        out2 = self.run_cmd(None, '--limit', '2', '--after-id', str(first.pk))
        self.assertEqual(out2.count('ATTEMPT-NO-ID       '), 2)

    def _ago(self, **kw):
        import datetime
        from django.utils import timezone
        return timezone.now() - datetime.timedelta(**kw)


class CouponRaceAtSettlementTests(CheckoutBase):
    """Two orders, one coupon with a single use left."""

    def setUp(self):
        super().setUp()
        self.coupon = Coupon.objects.create(code='LASTONE', online=True, usage_limit_total=1)
        self.a = self.pending(coupon_code='LASTONE')
        self.b = self.pending(coupon_code='LASTONE')

    def pay(self, data, pid):
        return self.confirm(data['order_id'], pid, pp_order(
            data['total_amount'], data['order_number'], pid=pid, status='COMPLETED',
            capture_id='CAP-' + pid))

    def test_both_open_paypal_then_second_to_settle_goes_to_staff_review(self):
        for data, pid in ((self.a, 'PP-AAAAA'), (self.b, 'PP-BBBBB')):
            attempt, res = self.begin(data['order_id'])
            self.assertEqual(res.status_code, 200)      # both pass eligibility
            res = self.attach(data['order_id'], attempt, pid=pid,
                              paypal=pp_order(data['total_amount'], data['order_number'], pid=pid))
            self.assertEqual(res.status_code, 200)
        first = self.pay(self.a, 'PP-AAAAA')
        second = self.pay(self.b, 'PP-BBBBB')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 202)
        self.assertTrue(second.data['payment_received'])
        b = self.order(self.b['order_id'])
        self.assertTrue(b.needs_review)
        self.assertNotEqual(b.payment_status, 'PAID')
        self.assertIn('[coupon_exhausted]', b.review_note)
        self.assertEqual(OrderPayment.objects.filter(order=b).count(), 1)   # money recorded
        self.assertEqual(CouponRedemption.objects.filter(coupon=self.coupon).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_first_settles_before_second_begin_blocks_second_attempt(self):
        self.assertEqual(self.pay(self.a, 'PP-AAAAA').status_code, 200)
        _, res = self.begin(self.b['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'coupon_used_up')
        self.assertIsNone(self.order(self.b['order_id']).paypal_attempt_id)

    def test_coupon_disabled_between_checkout_and_payment_still_settles_captured_money(self):
        Coupon.objects.filter(pk=self.coupon.pk).update(online=False)
        # Settlement keeps the existing rule (no re-validation of 'online' at the
        # final claim): the captured payment is never refused.
        res = self.pay(self.a, 'PP-AAAAA')
        self.assertIn(res.status_code, (200, 202))
        self.assertEqual(OrderPayment.objects.filter(order_id=self.a['order_id']).count(), 1)
