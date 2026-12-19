"""Oceanpayment round-2 checks (Codex P1 claims + extra local cases). FAKE credentials, the status
query is mocked. Each test states the SAFE behaviour; a failing test = the risk is real."""
import datetime
import threading
import uuid
from unittest import expectedFailure
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from Order import payments
from Order.models import (
    OceanPaymentAttempt as Attempt, OceanPaymentEvent, OrderInfo, OrderPayment)
from Order.oceanpayment import client, service
from Order.paypal_testkit import CheckoutMixin
from Order.test_oceanpayment import API, FAKE, OceanBase


class R2(OceanBase):
    def ans(self, attempt, **over):
        f = dict(account='100001', terminal=attempt.terminal, order_number=attempt.merchant_ref,
                 order_currency='USD', order_amount='%.2f' % attempt.expected_amount,
                 payment_id='', payment_results='2', auth_status='0', payment_dateTime='',
                 refund_status='0', chargeBack_status='0', duplicate_status='0')
        f.update(over)
        return f

    def mark_failed(self, attempt, pid='PFAIL'):
        service.apply_query_result(attempt.pk, self.ans(attempt, payment_results='0',
                                                        payment_id=pid))
        self.assertEqual(self.reload(attempt).state, Attempt.FAILED)

    def can_pay_again(self, order_id):
        _, res = self.prepare(order_id)
        return res.status_code == 200

    # ── Codex P1-1: late success after FAILED / CLOSED ───────────────────────
    def _late(self, closed_state, scripted):
        data, a, _ = self.prepared()
        if closed_state == Attempt.FAILED:
            self.mark_failed(a)
        else:
            Attempt.objects.filter(pk=a.pk).update(state=Attempt.CLOSED, closed_at=timezone.now())
        f = self.fields(a, payment_id='PLATE')
        self.server[a.merchant_ref] = scripted(a) if callable(scripted) else scripted
        self.notice(f)
        return data, a

    def _assert_protected(self, data, a, label):
        order = self.order(data['order_id'])
        self.assertIsNotNone(payments.cancellation_block_reason(order), label + ': can cancel')
        self.assertFalse(self.can_pay_again(data['order_id']), label + ': can pay again')

    def test_p1_1_late_success_then_query_error_FAILED(self):
        data, a = self._late(Attempt.FAILED, client.QueryError('timeout'))
        self._assert_protected(data, a, 'FAILED+query error')

    def test_p1_1_late_success_then_query_error_CLOSED(self):
        data, a = self._late(Attempt.CLOSED, client.QueryError('timeout'))
        self._assert_protected(data, a, 'CLOSED+query error')

    def test_p1_1_late_success_then_not_found_FAILED(self):
        data, a = self._late(Attempt.FAILED, lambda a: self.ans(a, payment_results='2'))
        self._assert_protected(data, a, 'FAILED+not found')

    def test_p1_1_late_success_then_pending_CLOSED(self):
        data, a = self._late(Attempt.CLOSED, lambda a: self.ans(
            a, payment_results='-1', payment_id='PLATE'))
        self._assert_protected(data, a, 'CLOSED+pending')

    def test_p1_1_late_success_confirmed_by_query_is_paid_once(self):
        data, a = self._late(Attempt.FAILED, lambda a: self.ans(
            a, payment_results='1', payment_id='PLATE'))
        order = self.order(data['order_id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)

    def test_p1_1_back_for_closed_attempt_does_not_query(self):
        data, a, _ = self.prepared()
        self.mark_failed(a)
        f = self.fields(a, payment_id='PLATE')
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='PLATE')
        self.client.post(API + 'back', f)
        order = self.order(data['order_id'])
        # SAFE = either settled/reviewed, or still blocked from a second payment
        self.assertTrue(order.payment_status == 'PAID' or order.needs_review
                        or not self.can_pay_again(data['order_id']), 'back on FAILED ignored')

    # ── Codex P1-2: immediate admin release ──────────────────────────────────
    # POLICY DECISION for Edward (not changed): release is allowed at any age; these two document
    # the risk. Marked expectedFailure so the suite stays green and flips loudly if policy changes.
    @expectedFailure
    def test_p1_2_manual_release_right_after_prepare(self):
        data, a, _ = self.prepared()
        released = service.manual_release(a.pk, 'staff')
        self.assertFalse(released, 'attempt released seconds after its params were handed out')

    @expectedFailure
    def test_p1_2_after_release_a_second_payment_can_start_while_old_params_live(self):
        """Documents the consequence: old params + new attempt = two payable forms."""
        data, a, res = self.prepared()
        old_params = res.data['params']
        service.manual_release(a.pk, 'staff')
        ok = self.can_pay_again(data['order_id'])
        self.assertFalse(ok and old_params, 'two valid payment forms for one order')

    # ── Codex P1-3: same-key retry skipping another REVIEW attempt ───────────
    def test_p1_3_same_key_replay_with_other_attempt_in_review(self):
        data, a, _ = self.prepared()
        self.mark_failed(a)                                    # A failed
        key_b, res_b = self.prepare(data['order_id'])   # B ready
        self.assertEqual(res_b.status_code, 200, res_b.content)
        b = Attempt.objects.get(pk=res_b.data['attempt_id'])
        f = self.fields(a, payment_id='PA-LATE')        # late success claim on A
        self.server[a.merchant_ref] = self.ans(a, payment_results='0', payment_id='PA-LATE')
        self.notice(f)
        self.assertEqual(self.reload(a).state, Attempt.REVIEW)
        _, again = self.prepare(data['order_id'], key=key_b)   # same key as B
        self.assertNotEqual(again.status_code, 200, 'B params re-issued while A is in REVIEW')

    # ── Codex P1-4: different payment id in notice vs query ──────────────────
    def test_p1_4_notice_pid_A_query_pid_B(self):
        data, a, _ = self.prepared()
        f = self.fields(a, payment_id='PID-A', payment_amount='')   # A's notice says: bad amount
        self.server[a.merchant_ref] = self.ans(a, payment_results='1', payment_id='PID-B')
        self.notice(f)
        order = self.order(data['order_id'])
        self.assertTrue(order.needs_review or order.payment_status != 'PAID',
                        'settled as PAID on B and ignored the different id A (+bad amount)')

    def test_p1_4_attempt_payment_id_and_payment_row_agree(self):
        data, a, _ = self.prepared()
        service.apply_query_result(a.pk, self.ans(a, payment_results='-1', payment_id='PID-A'))
        self.assertEqual(self.reload(a).payment_id, 'PID-A')
        service.apply_query_result(a.pk, self.ans(a, payment_results='1', payment_id='PID-B'))
        a = self.reload(a)
        pays = list(OrderPayment.objects.filter(order_id=data['order_id']))
        self.assertEqual(len(pays), 1)
        # two different ids for one reference: never silently PAID; both kept, staff decide
        self.assertTrue(self.order(data['order_id']).needs_review)
        self.assertEqual(a.state, Attempt.REVIEW)
        self.assertEqual((a.payment_id, pays[0].transaction_id), ('PID-A', 'PID-B'))
        # and when there is no conflict the two ids agree
        data2, a2, _ = self.prepared()
        service.apply_query_result(a2.pk, self.ans(a2, payment_results='-1', payment_id='PID-C'))
        service.apply_query_result(a2.pk, self.ans(a2, payment_results='1', payment_id='PID-C'))
        self.assertEqual(self.reload(a2).payment_id, 'PID-C')
        self.assertEqual(self.order(data2['order_id']).payment_status, 'PAID')

    # ── Codex P1-5: failed query with financial flags ────────────────────────
    def test_p1_5_failed_answer_with_refund_chargeback_duplicate_flags(self):
        for flag in ('refund_status', 'chargeBack_status', 'duplicate_status'):
            data, a, _ = self.prepared()
            service.apply_query_result(a.pk, self.ans(a, payment_results='0', payment_id='PX',
                                                      **{flag: '1'}))
            a = self.reload(a)
            self.assertNotEqual(a.state, Attempt.FAILED, '%s=1 on a failed answer released it' % flag)

    # ── extra local cases ────────────────────────────────────────────────────
    def test_one_cent_mismatch_in_notice_and_in_query(self):
        data, a, _ = self.prepared()
        cents = '%.2f' % (a.expected_amount - Decimal('0.01'))
        self.send_notice(a, payment_id='P1C', order_amount=cents, payment_amount=cents)
        order = self.order(data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        data2, a2, _ = self.prepared()
        service.apply_query_result(a2.pk, self.ans(a2, payment_results='1', payment_id='P2C',
                                                   order_amount=cents))
        self.assertNotEqual(self.order(data2['order_id']).payment_status, 'PAID')
        self.assertTrue(self.order(data2['order_id']).needs_review)

    def test_wrong_currency_never_paid(self):
        data, a, _ = self.prepared()
        self.send_notice(a, payment_id='PEUR', order_currency='EUR')
        self.assertNotEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_duplicate_success_does_not_double_finalize_or_mail(self):
        data, a, _ = self.prepared()
        with mock.patch.object(payments, 'finalize_paid_order') as fin:
            f = self.fields(a, payment_id='PD')
            for _ in range(3):
                self.notice(f)
            service.apply_query_result(a.pk, self.ans(a, payment_results='1', payment_id='PD'))
            self.client.post(API + 'back', f)
        self.assertEqual(fin.call_count, 1)
        self.assertEqual(OrderPayment.objects.filter(order_id=data['order_id']).count(), 1)

    def test_notice_for_cancelled_order_keeps_money_record_no_fulfilment(self):
        data, a, _ = self.prepared()
        Attempt.objects.filter(pk=a.pk).update(state=Attempt.CLOSED, closed_at=timezone.now())
        OrderInfo.objects.filter(pk=data['order_id']).update(order_status='CANCELED')
        self.send_notice(a, payment_id='PCAN')
        order = self.order(data['order_id'])
        self.assertTrue(order.needs_review)
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)

    def test_notice_after_order_price_change(self):
        data, a, _ = self.prepared()
        OrderInfo.objects.filter(pk=data['order_id']).update(total_amount=a.expected_amount + 5)
        self.send_notice(a, payment_id='PPRICE')
        order = self.order(data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)

    def test_flag_off_complete_config_old_attempt_still_resolves(self):
        data, a, _ = self.prepared()
        with override_settings(OCEANPAYMENT_ENABLED=False):
            self.assertEqual(self.prepare(data['order_id'])[1].status_code, 503)
            self.assertEqual(self.client.get(API + 'status/%s' % a.id).status_code, 200)
            self.send_notice(a, payment_id='POFF')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_flag_off_incomplete_config_fails_safe(self):
        data, a, _ = self.prepared()
        with override_settings(OCEANPAYMENT_ENABLED=False, OCEANPAYMENT_SECURE_CODE_CARD=''):
            self.assertEqual(self.prepare(data['order_id'])[1].status_code, 503)
            self.assertEqual(self.client.get(API + 'status/%s' % a.id).status_code, 503)
            self.assertEqual(self.client.post(API + 'notice', data='<response/>',
                                              content_type='application/xml').status_code, 503)
            self.assertEqual(self.client.get(API + 'capabilities').data['enabled'], False)
        with override_settings(OCEANPAYMENT_ENABLED=True, OCEANPAYMENT_ACCOUNT=''):
            self.assertEqual(self.client.get(API + 'capabilities').data['enabled'], False)
            self.assertEqual(self.prepare(data['order_id'])[1].status_code, 503)

    def test_status_of_other_user_attempt_is_404(self):
        data, a, _ = self.prepared()
        other = APIClient()
        other.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        self.assertEqual(other.get(API + 'status/%s' % a.id).status_code, 404)


@override_settings(**FAKE)
class R2Concurrency(CheckoutMixin, TransactionTestCase):
    def _client(self):
        c = APIClient()
        c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        c.force_login(self.user)
        return c

    def _race(self, *fns):
        results, barrier = [None] * len(fns), threading.Barrier(len(fns))

        def run(i, fn):
            try:
                barrier.wait(5)
                results[i] = fn()
            except BaseException as exc:      # noqa: BLE001
                results[i] = exc
            finally:
                connections.close_all()
        ts = [threading.Thread(target=run, args=(i, f), daemon=True) for i, f in enumerate(fns)]
        [t.start() for t in ts]
        [t.join(60) for t in ts]
        return results

    def _prep(self):
        data = self.pending()
        res = self._client().post(API + 'embedded/prepare', {
            'order_id': data['order_id'], 'idempotency_key': uuid.uuid4().hex}, format='json')
        attempt = Attempt.objects.get(pk=res.data['attempt_id'])
        helper = OceanBase('run')
        helper._seen = {}
        return data, attempt, helper

    def test_notice_back_reconcile_and_status_race_pay_once(self):
        data, attempt, helper = self._prep()
        f = helper.fields(attempt, payment_id='PAY-3WAY')
        answer = helper.answer_from(f)
        body = helper.xml(f)

        def notice():
            return APIClient().post(API + 'notice', data=body, content_type='application/xml')

        def back():
            return APIClient().post(API + 'back', f)

        def recon():
            return service.apply_query_result(attempt.pk, answer, source='reconcile')
        with mock.patch.object(payments, 'finalize_paid_order') as fin, mock.patch(
                'Order.oceanpayment.client.query_order', return_value=answer):
            res = self._race(notice, back, recon, notice, recon)
        self.assertFalse([r for r in res if isinstance(r, BaseException)], res)
        self.assertEqual(OrderPayment.objects.filter(order_id=data['order_id']).count(), 1)
        self.assertEqual(OrderInfo.objects.get(pk=data['order_id']).payment_status, 'PAID')
        self.assertEqual(fin.call_count, 1)
        self.assertEqual(Attempt.objects.get(pk=attempt.pk).state, Attempt.SUCCEEDED)

    def test_two_tabs_same_key_and_different_keys(self):
        data = self.pending()
        key = uuid.uuid4().hex

        def same():
            return self._client().post(API + 'embedded/prepare', {
                'order_id': data['order_id'], 'idempotency_key': key}, format='json')
        a, b = self._race(same, same)
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        self.assertEqual(a.data['params']['order_number'], b.data['params']['order_number'])
        self.assertEqual(Attempt.objects.filter(order_id=data['order_id']).count(), 1)

    def test_admin_release_racing_prepare_replay(self):
        data = self.pending()
        key = uuid.uuid4().hex
        c = self._client()
        first = c.post(API + 'embedded/prepare', {'order_id': data['order_id'],
                                                  'idempotency_key': key}, format='json')
        attempt = Attempt.objects.get(pk=first.data['attempt_id'])

        def replay():
            return self._client().post(API + 'embedded/prepare', {
                'order_id': data['order_id'], 'idempotency_key': key}, format='json')

        def release():
            return service.manual_release(attempt.pk, 'staff')
        rep, rel = self._race(replay, release)
        state = Attempt.objects.get(pk=attempt.pk).state
        # SAFE: params are never (re)issued for an attempt that ends up CLOSED
        self.assertFalse(rep.status_code == 200 and state == Attempt.CLOSED,
                         'replay=%s release=%s state=%s' % (rep.status_code, rel, state))

    def test_21_concurrent_unverified_notices_cap_at_20(self):
        data, attempt, helper = self._prep()

        def one(i):
            body = ('<response><notice_type>refund</notice_type><order_number>%s</order_number>'
                    '<payment_id>R%d</payment_id></response>' % (attempt.merchant_ref, i))
            return lambda: APIClient().post(API + 'notice', data=body,
                                            content_type='application/xml')
        res = self._race(*[one(i) for i in range(25)])
        self.assertTrue(all(getattr(r, 'content', b'') == b'receive-ok' for r in res), res)
        n = OceanPaymentEvent.objects.filter(attempt=attempt, verified=False).count()
        self.assertEqual(n, 20)
