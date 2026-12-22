"""Oceanpayment round-3 fixes: regression tests (T01, T02, T03, T04, T10). FAKE credentials, the
Oceanpayment status query is always mocked: nothing is sent anywhere. T03 needs real row locks, so
its test is a TransactionTestCase with threads and only means something on PostgreSQL."""
import datetime
import io
import threading
import uuid
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from Order import payments
from Order.models import (
    OceanPaymentAttempt as Attempt, OceanPaymentEvent, OrderInfo, OrderPayment)
from Order.oceanpayment import client, service
from Order.paypal_testkit import CheckoutMixin
from Order.test_oceanpayment import API, FAKE, OceanBase

CMD = 'Order.management.commands.reconcile_oceanpayment.query_order'


class R3Base(OceanBase):
    def ans(self, attempt, **over):
        f = dict(account='100001', terminal=attempt.terminal, order_number=attempt.merchant_ref,
                 order_currency='USD', order_amount='%.2f' % attempt.expected_amount,
                 payment_id='', payment_results='2', auth_status='0', payment_dateTime='',
                 refund_status='0', chargeBack_status='0', duplicate_status='0')
        f.update(over)
        return f

    def mark_closed(self, a):
        Attempt.objects.filter(pk=a.pk).update(state=Attempt.CLOSED, closed_at=timezone.now())

    def reconcile(self, answer, *args):
        out = io.StringIO()
        with mock.patch(CMD, **({'side_effect': answer}
                                if isinstance(answer, Exception) or callable(answer)
                                else {'return_value': answer})) as q:
            call_command('reconcile_oceanpayment', *args, '--min-age-minutes', '0',
                         stdout=out, stderr=io.StringIO())
        self.last_query_calls = q.call_count
        return out.getvalue()

    def late_review(self, pid='PL', closed='CLOSED'):
        """Order whose attempt was closed, then a signed success claim whose confirming query
        failed: the attempt sits in REVIEW (late success waiting for confirmation)."""
        data, a, _ = self.prepared()
        if closed == 'FAILED':
            service.apply_query_result(a.pk, self.ans(a, payment_results='0', payment_id='PF'))
        else:
            self.mark_closed(a)
        self.server[a.merchant_ref] = client.QueryError('timeout')
        self.notice(self.fields(a, payment_id=pid))
        self.assertEqual(self.reload(a).state, Attempt.REVIEW)
        return data, a


@override_settings(**FAKE)
class T02ReconcileLateReview(R3Base):
    def test_closed_late_success_is_selected_and_settled(self):
        data, a = self.late_review()
        out = self.reconcile(self.ans(a, payment_results='1', payment_id='PL'), '--apply')
        self.assertIn(a.merchant_ref, out)
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
        self.assertEqual(self.reload(a).state, Attempt.SUCCEEDED)

    def test_failed_late_success_is_selected_and_settled(self):
        data, a = self.late_review(closed='FAILED')
        out = self.reconcile(self.ans(a, payment_results='1', payment_id='PL'), '--apply')
        self.assertIn(a.merchant_ref, out)
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_dry_run_selects_but_changes_nothing(self):
        data, a = self.late_review()
        out = self.reconcile(self.ans(a, payment_results='1', payment_id='PL'))
        self.assertIn(a.merchant_ref, out)
        self.assertEqual(self.reload(a).state, Attempt.REVIEW)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')

    def test_settlement_checks_still_apply(self):
        # confirmed success, but a refund indicator: recorded + parked for staff, never auto-PAID
        data, a = self.late_review()
        self.reconcile(self.ans(a, payment_results='1', payment_id='PL', refund_status='1'),
                       '--apply')
        order = self.order(data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)
        self.assertEqual(self.reload(a).state, Attempt.REVIEW)

    def test_review_for_other_reasons_is_never_selected(self):
        # refund / duplicate / amount-conflict / pre-auth REVIEWs carry other notes (or none)
        data, a, _ = self.prepared()
        for note in ('duplicate payment', 'needs review', 'payment id conflict',
                     'failed answer with financial flag(s): refund_status',
                     'pre-authorisation (authType 1) reported pending', ''):
            Attempt.objects.filter(pk=a.pk).update(state=Attempt.REVIEW, note=note,
                                                   last_checked_at=None)
            out = self.reconcile(self.ans(a, payment_results='1', payment_id='PX'), '--apply',
                                 '--late-days', '30')
            self.assertNotIn(a.merchant_ref, out, note)
            self.assertEqual(self.last_query_calls, 0, note)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')

    def test_recheck_interval(self):
        data, a = self.late_review()
        out = self.reconcile(client.QueryError('timeout'), '--apply')        # checked, failed
        self.assertIn(a.merchant_ref, out)
        out = self.reconcile(self.ans(a, payment_results='1', payment_id='PL'), '--apply')
        self.assertNotIn(a.merchant_ref, out)                                 # too soon
        self.assertEqual(self.last_query_calls, 0)
        Attempt.objects.filter(pk=a.pk).update(
            last_checked_at=timezone.now() - datetime.timedelta(minutes=31))
        out = self.reconcile(self.ans(a, payment_results='1', payment_id='PL'), '--apply')
        self.assertIn(a.merchant_ref, out)
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_window_expiry_stops_querying_and_alerts_once(self):
        data, a = self.late_review()
        OceanPaymentEvent.objects.filter(attempt=a).update(
            created_at=timezone.now() - datetime.timedelta(days=9))
        mail.outbox = []
        out = self.reconcile(self.ans(a, payment_results='1', payment_id='PL'), '--apply')
        self.assertNotIn(a.merchant_ref, out)
        self.assertEqual(self.last_query_calls, 0)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        self.assertEqual(len([m for m in mail.outbox if 'still unconfirmed' in m.subject]), 1)
        self.reconcile(self.ans(a, payment_results='1', payment_id='PL'), '--apply')
        self.assertEqual(len([m for m in mail.outbox if 'still unconfirmed' in m.subject]), 1)

    def test_limit_is_respected(self):
        data, a = self.late_review()
        out = self.reconcile(self.ans(a, payment_results='1', payment_id='PL'), '--apply',
                             '--limit', '0')
        self.assertEqual(self.last_query_calls, 0, out)

    def test_alert_wording_is_honest(self):
        data, a = self.late_review()
        text = ' '.join(m.subject + ' ' + m.body for m in mail.outbox)
        self.assertNotIn('reconcile_oceanpayment retries', text)
        self.assertIn('--apply', text)
        self.assertIn('nobody retries', text)

    def test_unconfirmed_notice_while_pending_wording(self):
        data, a, _ = self.prepared()
        self.server[a.merchant_ref] = client.QueryError('timeout')
        self.notice(self.fields(a, payment_id='PPEND'))
        text = ' '.join(m.body for m in mail.outbox)
        self.assertNotIn('reconcile_oceanpayment retries', text)
        self.assertIn('If the reconcile_oceanpayment job is scheduled', text)


@override_settings(**FAKE)
class T01T04LaterClaims(R3Base):
    def paid_with(self, pid='PID-A'):
        data, a, _ = self.prepared()
        self.send_notice(a, payment_id=pid)
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
        mail.outbox = []
        return data, a

    def assertUntouched(self, data, a, pid='PID-A', rows=1):
        order = self.order(data['order_id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), rows)
        self.assertEqual(self.reload(a).state, Attempt.SUCCEEDED)
        self.assertEqual(self.reload(a).payment_id, pid)

    # T04: another payment id after the order is settled
    def test_notice_other_payment_id_query_returns_original(self):
        data, a = self.paid_with()
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='PID-A')
        with mock.patch.object(payments, 'finalize_paid_order') as fin:
            self.notice(self.fields(a, payment_id='PID-B'))
        self.assertEqual(fin.call_count, 0)
        self.assertUntouched(data, a)
        order = self.order(data['order_id'])
        self.assertTrue(order.needs_review)
        self.assertIn('PID-B', order.review_note)
        self.assertTrue(mail.outbox)
        self.assertTrue(OceanPaymentEvent.objects.filter(
            attempt=a, payment_id='PID-B', outcome='late_claim_flagged').exists())

    def test_notice_other_payment_id_query_timeout(self):
        data, a = self.paid_with()
        self.server[a.merchant_ref] = client.QueryError('timeout')
        self.notice(self.fields(a, payment_id='PID-B'))
        self.assertUntouched(data, a)
        self.assertTrue(self.order(data['order_id']).needs_review)

    def test_back_other_payment_id_query_returns_original(self):
        data, a = self.paid_with()
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='PID-A')
        self.client.post(API + 'back', self.fields(a, payment_id='PID-B'))
        self.assertUntouched(data, a)
        self.assertTrue(self.order(data['order_id']).needs_review)
        self.assertTrue(mail.outbox)

    def test_notice_other_payment_id_query_confirms_second_payment_keeps_both(self):
        data, a = self.paid_with()
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='PID-B')
        with mock.patch.object(payments, 'finalize_paid_order') as fin:
            self.notice(self.fields(a, payment_id='PID-B'))
        self.assertEqual(fin.call_count, 0)
        order = self.order(data['order_id'])
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)
        self.assertTrue(order.needs_review)

    def test_payment_id_conflict_is_not_hidden_by_many_events(self):
        data, a, _ = self.prepared()
        self.server[a.merchant_ref] = client.QueryError('timeout')
        self.notice(self.fields(a, payment_id='PID-X', push_dateTime='2026-12-18 09:00:00'))
        for i in range(25):
            self.notice(self.fields(a, payment_id='PID-Q',
                                    push_dateTime='2026-12-18 10:%02d:00' % i))
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='PID-Q')
        self.client.post(API + 'back', self.fields(a, payment_id='PID-Q',
                                                   push_dateTime='2026-12-18 11:00:00'))
        order = self.order(data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)

    def test_amount_conflict_is_not_hidden_by_many_events(self):
        data, a, _ = self.prepared()
        self.server[a.merchant_ref] = client.QueryError('timeout')
        self.notice(self.fields(a, payment_id='PID-Q', push_dateTime='2026-12-18 09:00:00',
                                payment_amount='1.00'))
        for i in range(25):
            self.notice(self.fields(a, payment_id='PID-Q',
                                    push_dateTime='2026-12-18 10:%02d:00' % i))
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='PID-Q')
        self.client.post(API + 'back', self.fields(a, payment_id='PID-Q',
                                                   push_dateTime='2026-12-18 11:00:00'))
        self.assertNotEqual(self.order(data['order_id']).payment_status, 'PAID')

    # T01: charged amount of a later claim
    def test_later_notice_short_amount_is_flagged(self):
        data, a = self.paid_with('P4')
        with mock.patch.object(payments, 'finalize_paid_order') as fin:
            self.send_notice(a, payment_id='P4',
                             payment_amount='%.2f' % (a.expected_amount - 5))
        self.assertEqual(fin.call_count, 0)
        self.assertUntouched(data, a, 'P4')
        order = self.order(data['order_id'])
        self.assertTrue(order.needs_review)
        self.assertIn('charged amount', order.review_note)
        self.assertTrue(mail.outbox)

    def test_later_back_wrong_amount_is_flagged(self):
        data, a = self.paid_with('P4B')
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='P4B')
        self.client.post(API + 'back', self.fields(a, payment_id='P4B', payment_amount='1.00'))
        self.assertUntouched(data, a, 'P4B')
        self.assertTrue(self.order(data['order_id']).needs_review)

    def test_back_first_then_wrong_notice(self):
        data, a, _ = self.prepared()
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='P5')
        self.client.post(API + 'back', self.fields(a, payment_id='P5'))
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
        mail.outbox = []
        self.send_notice(a, payment_id='P5', payment_amount='1.00')
        self.assertUntouched(data, a, 'P5')
        self.assertTrue(self.order(data['order_id']).needs_review)
        self.assertTrue(mail.outbox)

    def test_later_empty_amount_is_recorded_neutrally(self):
        # Oceanpayment (2026-12-21): payment_amount is not guaranteed; an empty / "null" /
        # missing one on a later success claim is normal: no flag, no alert, nothing changes.
        for n, value in enumerate(('', 'null', ' NULL ', None)):
            mail.outbox = []
            pid = 'P4C%d' % n
            data, a = self.paid_with(pid)
            over = {} if value is None else {'payment_amount': value}
            f = self.fields(a, payment_id=pid, **over)
            if value is None:
                f.pop('payment_amount')
            self.notice(f)
            self.assertUntouched(data, a, pid)
            self.assertFalse(self.order(data['order_id']).needs_review)
            self.assertEqual(mail.outbox, [], value)
            self.assertFalse(OceanPaymentEvent.objects.filter(
                attempt=a, source='notice', outcome='late_claim_flagged').exists())

    def test_correct_redelivery_stays_silent_and_pays_once(self):
        data, a, _ = self.prepared()
        with mock.patch.object(payments, 'finalize_paid_order') as fin:
            f = self.fields(a, payment_id='P6')
            self.notice(f)
            mail.outbox = []
            self.notice(f)
            self.notice(f)
        self.assertEqual(fin.call_count, 1)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(self.order(data['order_id']).needs_review)
        self.assertEqual(OrderPayment.objects.filter(order_id=data['order_id']).count(), 1)

    def test_repeated_conflicting_claim_alerts_once_and_keeps_note_short(self):
        data, a = self.paid_with()
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='PID-A')
        f = self.fields(a, payment_id='PID-B')
        for _ in range(3):
            self.notice(f)
        self.assertEqual(len(mail.outbox), 1)
        note = self.order(data['order_id']).review_note
        self.assertEqual(note.count('PID-B'), 1)

    def test_flag_keeps_earlier_review_note(self):
        data, a = self.paid_with()
        OrderInfo.objects.filter(pk=data['order_id']).update(review_note='earlier note')
        self.send_notice(a, payment_id='PID-A', payment_amount='1.00')
        self.assertTrue(self.order(data['order_id']).review_note.startswith('earlier note | '))


@override_settings(**FAKE)
class T10BillingCountry(R3Base):
    def country(self, value, **billing):
        data = self.pending()
        body = dict(billing)
        if value is not ...:
            body['country'] = value
        _k, res = self.prepare(data['order_id'], billing=body)
        return res

    def test_valid_codes(self):
        for raw, want in (('US', 'US'), ('CA', 'CA'), ('GB', 'GB'), ('de', 'DE'),
                          ('  ca  ', 'CA'), ('Gb', 'GB')):
            res = self.country(raw, state={'CA': 'ON', 'US': 'NY'}.get(want, 'SX'))
            self.assertEqual(res.status_code, 200, (raw, res.content))
            self.assertEqual(res.data['params']['billing_country'], want)
            self.assertEqual(Attempt.objects.get(pk=res.data['attempt_id'])
                             .billing_snapshot['country'], want)

    def test_full_names_and_junk_are_rejected_not_truncated(self):
        # (names that are now MAPPED to a code are covered in test_oceanpayment_round4)
        for raw in ('ZZ', 'AA', 'QQ', '1A', 'U', '??', 'Narnia', 'United Narnia'):
            res = self.country(raw)
            self.assertEqual(res.status_code, 400, raw)
            self.assertIn('country', res.data.get('fields', []), raw)
        self.assertEqual(Attempt.objects.count(), 0)

    def test_non_string_values_are_rejected(self):
        for raw in (12, ['US'], {'a': 1}):
            res = self.country(raw)
            self.assertEqual(res.status_code, 400, raw)

    def test_empty_country_falls_back_to_shipping_country_as_before(self):
        for raw in ('', None, '   ', ...):
            res = self.country(raw)
            self.assertEqual(res.status_code, 200, (raw, res.content))
            self.assertEqual(res.data['params']['billing_country'], 'US')

    def test_every_listed_code_is_accepted(self):
        from Order.oceanpayment.countries import ISO_3166_ALPHA2
        self.assertEqual(len(ISO_3166_ALPHA2), 249)
        self.assertNotIn('XK', ISO_3166_ALPHA2)
        order = self.order(self.pending()['order_id'])
        for code in sorted(ISO_3166_ALPHA2):
            state = {'US': 'NY', 'CA': 'ON', 'AU': 'NSW'}.get(code, 'SX')
            try:
                snap = service.resolve_billing(order, {'country': code, 'first_name': 'A',
                                                       'last_name': 'B', 'state': state},
                                               '1.1.1.1')
            except service.ServiceError as exc:     # sanctioned countries are refused
                self.assertEqual(exc.code, 'billing_country_sanctioned', code)
                continue
            self.assertEqual(snap['country'], code)


# ── T03: real PostgreSQL row locks ─────────────────────────────────────────────

@override_settings(**FAKE)
class T03BackRacesFailure(CheckoutMixin, TransactionTestCase):
    """A verified success back must never leave the attempt FAILED (a new payment could start).
    Meaningful on PostgreSQL only: SQLite has no row locks."""

    def _client(self):
        c = APIClient()
        c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        c.force_login(self.user)
        return c

    def _prep(self):
        data = self.pending()
        res = self._client().post(API + 'embedded/prepare', {
            'order_id': data['order_id'], 'idempotency_key': uuid.uuid4().hex}, format='json')
        self.assertEqual(res.status_code, 200)
        helper = OceanBase('run')
        helper._seen = {}
        return data, Attempt.objects.get(pk=res.data['attempt_id']), helper

    def _race_back_against_failure(self, make_back, query):
        """Another transaction (this thread) locks order + attempt and sets the attempt FAILED;
        while it still holds the locks the back request starts. Without the re-read under the
        lock the back sees READY, parks nothing, and FAILED is committed afterwards."""
        data, attempt, helper = self._prep()
        back_fields = make_back(helper, attempt)
        result = {}

        def back():
            try:
                result['res'] = APIClient().post(API + 'back', back_fields)
            except BaseException as exc:      # noqa: BLE001
                result['res'] = exc
            finally:
                connections.close_all()
        with mock.patch('Order.oceanpayment.client.query_order', side_effect=query):
            with transaction.atomic():
                OrderInfo.objects.select_for_update().get(pk=data['order_id'])      # order FIRST
                Attempt.objects.select_for_update().get(pk=attempt.pk)
                thread = threading.Thread(target=back, daemon=True)
                thread.start()
                thread.join(1.5)              # the back must be blocked (or finish: old code)
                Attempt.objects.filter(pk=attempt.pk).update(
                    state=Attempt.FAILED, closed_at=timezone.now())
            thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertFalse(isinstance(result.get('res'), BaseException), result)
        return data, attempt

    def test_success_back_after_concurrent_failed_update_is_parked_not_failed(self):
        data, attempt = self._race_back_against_failure(
            lambda h, a: h.fields(a, payment_id='PBACK'), client.QueryError('timeout'))
        attempt = Attempt.objects.get(pk=attempt.pk)
        self.assertEqual(attempt.state, Attempt.REVIEW)
        self.assertTrue(OceanPaymentEvent.objects.filter(
            attempt=attempt, source='back', verified=True, payment_status='1').exists())
        # and no second payment can start while a verified success exists
        res = self._client().post(API + 'embedded/prepare', {
            'order_id': data['order_id'], 'idempotency_key': uuid.uuid4().hex}, format='json')
        self.assertNotEqual(res.status_code, 200)

    def test_confirming_query_after_the_race_settles(self):
        def make(h, a):
            f = h.fields(a, payment_id='PBACK2')
            self._answer = h.answer_from(f)
            return f
        data, attempt = self._race_back_against_failure(
            make, lambda ref: self._answer)
        self.assertEqual(Attempt.objects.get(pk=attempt.pk).state, Attempt.SUCCEEDED)
        self.assertEqual(OrderInfo.objects.get(pk=data['order_id']).payment_status, 'PAID')

    def test_failed_back_does_not_take_the_lock_path_and_still_records(self):
        data, attempt, helper = self._prep()
        f = helper.fields(attempt, payment_id='PNO', payment_status='0')
        with mock.patch('Order.oceanpayment.client.query_order',
                        side_effect=client.QueryError('x')):
            APIClient().post(API + 'back', f)
        self.assertTrue(OceanPaymentEvent.objects.filter(attempt=attempt, source='back').exists())
        self.assertEqual(Attempt.objects.get(pk=attempt.pk).state, Attempt.READY)

    def test_runs_on_postgres(self):
        if connection.vendor != 'postgresql':
            self.skipTest('lock behaviour needs PostgreSQL')


# ── T05 / T08: the replayed prepare (same key, same body) is the "still valid?" check ──────────

@override_settings(**FAKE)
class T05ReplayIsTheValidityCheck(R3Base):
    """The storefront re-sends the SAME prepare body before it resubmits held parameters. It may
    only submit when this answers 200 with the very same attempt and parameters. Everything else
    must answer without parameters. (Frontend rules: src/lib/oceanPaymentSession.ts.)"""

    def setUp(self):
        super().setUp()
        self.data, self.attempt, self.first = self.prepared()
        self.key = Attempt.objects.get(pk=self.attempt.pk).idempotency_key

    def replay(self, **kw):
        _k, res = self.prepare(self.data['order_id'], key=self.key, **kw)
        return res

    def assertRefused(self, res, code=None):
        self.assertEqual(res.status_code, 409, res.content)
        self.assertNotIn('params', res.data)
        if code:
            self.assertEqual(res.data['code'], code)

    def test_still_valid_returns_the_identical_attempt_and_params(self):
        res = self.replay()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['attempt_id'], self.first.data['attempt_id'])
        self.assertEqual(res.data['params'], self.first.data['params'])
        self.assertEqual(res.data['amount'], self.first.data['amount'])
        self.assertEqual(res.data['state'], 'ready')

    def test_released_attempt_is_refused(self):
        Attempt.objects.filter(pk=self.attempt.pk).update(
            state=Attempt.CLOSED, closed_at=timezone.now())
        self.assertRefused(self.replay(), 'attempt_closed')

    def test_review_attempt_is_refused(self):
        Attempt.objects.filter(pk=self.attempt.pk).update(state=Attempt.REVIEW)
        self.assertRefused(self.replay(), 'payment_in_progress')

    def test_pending_attempt_is_refused(self):
        Attempt.objects.filter(pk=self.attempt.pk).update(state=Attempt.PENDING)
        self.assertRefused(self.replay(), 'payment_in_progress')

    def test_cancelled_order_is_refused(self):
        OrderInfo.objects.filter(pk=self.data['order_id']).update(order_status='CANCELED')
        res = self.replay()
        self.assertNotEqual(res.status_code, 200)
        self.assertNotIn('params', res.data)

    def test_paid_order_is_refused(self):
        OrderInfo.objects.filter(pk=self.data['order_id']).update(payment_status='PAID')
        res = self.replay()
        self.assertNotEqual(res.status_code, 200)
        self.assertNotIn('params', res.data)

    def test_changed_total_is_refused(self):
        OrderInfo.objects.filter(pk=self.data['order_id']).update(
            total_amount=OrderInfo.objects.get(pk=self.data['order_id']).total_amount + 5)
        res = self.replay()
        self.assertNotEqual(res.status_code, 200)
        self.assertNotIn('params', res.data)

    def test_other_billing_with_the_same_key_is_refused(self):
        res = self.replay(billing={'first_name': 'Someone', 'last_name': 'Else'})
        self.assertRefused(res, 'idempotency_conflict')

    def test_replay_is_read_only_and_does_not_open_a_second_attempt(self):
        for _ in range(3):
            self.assertEqual(self.replay().status_code, 200)
        self.assertEqual(Attempt.objects.filter(order_id=self.data['order_id']).count(), 1)

    def test_the_same_key_for_another_order_is_never_answered_with_this_orders_params(self):
        other = self.pending()
        _k, res = self.prepare(other['order_id'], key=self.key)
        self.assertEqual(res.status_code, 200)
        self.assertNotEqual(res.data['attempt_id'], self.first.data['attempt_id'])
        self.assertNotEqual(res.data['params']['order_number'],
                            self.first.data['params']['order_number'])


# ── round 4 (Codex P1-3 / P1-4 / P1-5) ─────────────────────────────────────────

@override_settings(**FAKE)
class R4ReplayWithSuccessClaim(R3Base):
    """P1-3: a READY attempt that already has a verified success claim (its confirming query timed
    out) must never get its payment parameters handed out again."""

    def setUp(self):
        super().setUp()
        self.data, self.attempt, self.first = self.prepared()
        self.key = Attempt.objects.get(pk=self.attempt.pk).idempotency_key

    def replay(self):
        return self.prepare(self.data['order_id'], key=self.key)[1]

    def test_ready_with_unconfirmed_success_back_is_refused(self):
        self.assertEqual(self.replay().status_code, 200)            # before: still valid
        def timeout(_ref):
            raise client.QueryError('timeout')
        # a signed success back whose confirming query times out: the attempt stays READY
        self.assertTrue(service.handle_back(self.fields(self.attempt, payment_id='PCLAIM'),
                                            query=timeout))
        self.assertEqual(self.reload(self.attempt).state, Attempt.READY)
        self.assertTrue(service._has_success_claim(self.attempt))
        res = self.replay()
        self.assertEqual(res.status_code, 409, res.content)
        self.assertNotIn('params', res.data)
        self.assertEqual(res.data['code'], 'payment_in_progress')
        self.assertEqual(self.reload(self.attempt).state, Attempt.READY)   # nothing else changed
        self.assertEqual(Attempt.objects.filter(order_id=self.data['order_id']).count(), 1)

    def test_ready_with_verified_success_notice_event_is_refused(self):
        OceanPaymentEvent.objects.create(
            attempt=self.attempt, source='notice', payload_hash='h' * 64, verified=True,
            payment_status='1', payload={})
        res = self.replay()
        self.assertEqual(res.status_code, 409)
        self.assertNotIn('params', res.data)

    def test_unverified_or_query_only_evidence_does_not_block(self):
        OceanPaymentEvent.objects.create(
            attempt=self.attempt, source='notice', payload_hash='u' * 64, verified=False,
            payment_status='1', payload={})
        OceanPaymentEvent.objects.create(
            attempt=self.attempt, source='query', payload_hash='q' * 64, verified=True,
            payment_status='1', payload={})
        self.assertEqual(self.replay().status_code, 200)


@override_settings(**FAKE)
class R4ReconcileRecheckAndFlags(R3Base):
    def test_review_reason_changed_while_query_in_flight_is_not_settled(self):
        data, a = self.late_review()
        answer = self.ans(a, payment_results='1', payment_id='PL')

        def moves_then_answers(_ref):
            # what a concurrent path does while the reconcile query is on the wire
            Attempt.objects.filter(pk=a.pk).update(note='duplicate payment')
            return answer
        out = self.reconcile(moves_then_answers, '--apply')
        self.assertIn('review_reason_changed', out)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        self.assertEqual(self.reload(a).state, Attempt.REVIEW)
        self.assertEqual(self.reload(a).note, 'duplicate payment')
        self.assertFalse(OrderPayment.objects.filter(order_id=data['order_id']).exists())

    def test_attempt_that_became_review_after_selection_is_not_settled(self):
        # selected as a live attempt, parked for manual reasons before the answer is applied
        data, a, _ = self.prepared()
        Attempt.objects.filter(pk=a.pk).update(state=Attempt.PENDING)
        answer = self.ans(a, payment_results='1', payment_id='PX')

        def moves(_ref):
            Attempt.objects.filter(pk=a.pk).update(state=Attempt.REVIEW, note='payment id conflict')
            return answer
        out = self.reconcile(moves, '--apply')
        self.assertIn('review_reason_changed', out)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')

    def test_unchanged_late_review_is_still_settled(self):
        data, a = self.late_review()
        out = self.reconcile(self.ans(a, payment_results='1', payment_id='PL'), '--apply')
        self.assertNotIn('review_reason_changed', out)
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def _assert_manual_then_success_never_settles(self, data, a):
        self.assertTrue(self.reload(a).note.startswith(service.LATE_CLAIM_MANUAL_PREFIX))
        # no longer in the automatic queue
        out = self.reconcile(self.ans(a, payment_results='1', payment_id='PL'), '--apply')
        self.assertNotIn(a.merchant_ref, out)
        self.assertEqual(self.last_query_calls, 0)
        # and an ordinary success answer from any other path cannot settle it either
        res = service.apply_query_result(a.pk, self.ans(a, payment_results='1', payment_id='PL'),
                                         source='notice')
        self.assertEqual(res, 'manual_review_hold')
        self.assertEqual(self.reload(a).state, Attempt.REVIEW)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')

    def test_late_success_then_refund_flag_then_success(self):
        data, a = self.late_review()
        mail.outbox = []
        out = self.reconcile(self.ans(a, payment_results='0', refund_status='1'), '--apply')
        self.assertIn('review_late_claim_flags', out)
        self.assertTrue(any('manual handling' in m.subject for m in mail.outbox))
        self._assert_manual_then_success_never_settles(data, a)

    def test_late_success_then_chargeback_flag_then_success(self):
        data, a = self.late_review()
        mail.outbox = []
        out = self.reconcile(self.ans(a, payment_results='0', chargeBack_status='1'), '--apply')
        self.assertIn('review_late_claim_flags', out)
        self.assertTrue(any('manual handling' in m.subject for m in mail.outbox))
        self._assert_manual_then_success_never_settles(data, a)

    def test_late_success_then_preauthorisation_then_success(self):
        data, a = self.late_review()
        mail.outbox = []
        out = self.reconcile(self.ans(a, payment_results='-1', auth_status='1'), '--apply')
        self.assertIn('review_late_claim_preauth', out)
        self.assertTrue(any('manual handling' in m.subject for m in mail.outbox))
        self._assert_manual_then_success_never_settles(data, a)

    # round 5 (Codex P1-5): the evidence must leave the automatic queue even when the same
    # verified answer ALSO disagrees on amount / currency
    def _mismatch_case(self, a, **over):
        mail.outbox = []
        out = self.reconcile(self.ans(a, **over), '--apply')
        self.assertIn('mismatch_late_claim_manual', out)
        subjects = [m.subject for m in mail.outbox]
        self.assertTrue(any('does not match' in x for x in subjects), subjects)   # alert kept
        self.assertTrue(any('manual handling' in x for x in subjects), subjects)

    def test_r5_refund_flag_with_amount_mismatch_still_goes_manual(self):
        data, a = self.late_review()
        self._mismatch_case(a, payment_results='0', refund_status='1', order_amount='1.00')
        self._assert_manual_then_success_never_settles(data, a)

    def test_r5_chargeback_flag_with_currency_mismatch_still_goes_manual(self):
        data, a = self.late_review()
        self._mismatch_case(a, payment_results='0', chargeBack_status='1', order_currency='EUR')
        self._assert_manual_then_success_never_settles(data, a)

    def test_r5_duplicate_flag_with_amount_mismatch_still_goes_manual(self):
        data, a = self.late_review()
        self._mismatch_case(a, payment_results='0', duplicate_status='1', order_amount='1.00')
        self._assert_manual_then_success_never_settles(data, a)

    def test_r5_preauth_with_amount_mismatch_still_goes_manual(self):
        data, a = self.late_review()
        self._mismatch_case(a, payment_results='-1', auth_status='3', order_amount='1.00')
        self._assert_manual_then_success_never_settles(data, a)

    def test_r5_mismatch_without_financial_evidence_keeps_waiting(self):
        data, a = self.late_review()
        out = self.reconcile(self.ans(a, payment_results='0', order_amount='1.00'), '--apply')
        self.assertIn('mismatch_ignored', out)
        self.assertEqual(self.reload(a).note, service.LATE_CLAIM_NOTE)

    def test_plain_failed_answer_without_flags_keeps_waiting(self):
        data, a = self.late_review()
        out = self.reconcile(self.ans(a, payment_results='0'), '--apply')
        self.assertIn('failure_ignored_after_success', out)
        self.assertEqual(self.reload(a).note, service.LATE_CLAIM_NOTE)

    def test_flags_on_a_succeeded_attempt_are_unchanged(self):
        data, a, _ = self.prepared()
        service.apply_query_result(a.pk, self.ans(a, payment_results='1', payment_id='PS'))
        self.assertEqual(self.reload(a).state, Attempt.SUCCEEDED)
        res = service.apply_query_result(a.pk, self.ans(a, payment_results='0', refund_status='1'))
        self.assertEqual(res, 'failure_ignored_after_success')
        self.assertEqual(self.reload(a).state, Attempt.SUCCEEDED)


@override_settings(**FAKE)
class R5SuccessStatusWhitespace(R3Base):
    """Codex P1-3 (round 5): a verified success whose payment_status has spaces is a success claim."""

    def setUp(self):
        super().setUp()
        self.data, self.attempt, self.first = self.prepared()
        self.key = Attempt.objects.get(pk=self.attempt.pk).idempotency_key

    def _timeout(self, _ref):
        raise client.QueryError('timeout')

    def _replay_refused(self, state=Attempt.READY):
        self.assertEqual(self.reload(self.attempt).state, state)
        self.assertTrue(service._has_success_claim(self.attempt))
        res = self.prepare(self.data['order_id'], key=self.key)[1]
        self.assertEqual(res.status_code, 409, res.content)
        self.assertNotIn('params', res.data)

    def test_back_with_spaced_status_and_query_timeout_refuses_replay(self):
        self.assertTrue(service.handle_back(
            self.fields(self.attempt, payment_id='PW', payment_status=' 1 '), query=self._timeout))
        ev = OceanPaymentEvent.objects.get(attempt=self.attempt, source='back')
        self.assertEqual(ev.payment_status, '1')                      # searchable column normalised
        self.assertEqual(ev.payload['payment_status'], ' 1 ')         # raw message kept for audit
        self._replay_refused()

    def test_notice_with_spaced_status_and_query_timeout_refuses_replay(self):
        self.server[self.attempt.merchant_ref] = client.QueryError('timeout')
        self.notice(self.fields(self.attempt, payment_id='PW', payment_status='1 '))
        self._replay_refused(state=Attempt.PENDING)     # a notice parks it PENDING (also refused)

    def test_legacy_event_row_with_spaces_is_still_a_claim(self):
        OceanPaymentEvent.objects.create(
            attempt=self.attempt, source='back', payload_hash='w' * 64, verified=True,
            payment_status=' 1', payload={})
        self._replay_refused()

    def test_long_padding_does_not_push_the_status_out(self):
        self.assertTrue(service.handle_back(
            self.fields(self.attempt, payment_id='PW', payment_status=' ' * 15 + '1'),
            query=self._timeout))
        self._replay_refused()
