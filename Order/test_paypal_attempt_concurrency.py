"""Real PostgreSQL concurrency: separate connections, explicit barriers.

Each test makes one transaction hold a row lock while a second request (its own
thread and connection) blocks on it, then lets the first finish and asserts the
second sees the committed state and refuses/serialises correctly."""
import threading
import time
import uuid
from unittest import mock

from django.core import mail
from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from General.models import Address, Coupon, CouponRedemption
from Order import payments
from Order.models import CompleteSet, OrderInfo, OrderPayment
from Order.paypal_testkit import FETCH, CheckoutMixin, pp_order
from Order.views import _cancel_orders


def run_in_thread(fn, results, key):
    def target():
        try:
            results[key] = fn()
        except BaseException as exc:      # noqa: BLE001 - surfaced by the test
            results[key] = exc
        finally:
            connections.close_all()
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


class Holder:
    """Holds a row lock in its own thread/connection until released."""

    def __init__(self, order_id, action=None):
        self.locked = threading.Event()
        self.release = threading.Event()
        self.error = None

        def hold():
            try:
                with transaction.atomic():
                    OrderInfo.objects.select_for_update().get(pk=order_id)
                    self.locked.set()
                    self.release.wait(10)
                    if action:
                        action()
            except BaseException as exc:    # noqa: BLE001
                self.error = exc
            finally:
                self.locked.set()
                connections.close_all()
        self.thread = threading.Thread(target=hold, daemon=True)
        self.thread.start()
        assert self.locked.wait(10)

    def finish(self):
        self.release.set()
        self.thread.join(15)
        assert self.error is None, self.error


class ConcurrencyTests(CheckoutMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.data = self.pending()
        self.oid = self.data['order_id']
        self.number, self.total = self.data['order_number'], self.data['total_amount']

    def api(self):
        client = APIClient()
        client.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
        client.force_login(self.user)
        return client

    def blocked_for(self, seconds=0.6):
        time.sleep(seconds)     # let the second request reach (and wait on) the row lock

    # -- begin vs cancel ---------------------------------------------------
    def test_cancel_wins_the_lock_first_begin_refuses(self):
        holder = Holder(self.oid, action=lambda: _cancel_orders(
            OrderInfo.objects.filter(pk=self.oid)))
        results = {}
        t = run_in_thread(lambda: self.begin(self.oid, client=self.api())[1], results, 'begin')
        self.blocked_for()
        self.assertTrue(t.is_alive())               # genuinely waiting on the order lock
        holder.finish()
        t.join(15)
        self.assertEqual(results['begin'].status_code, 409)
        self.assertEqual(results['begin'].data['code'], 'order_not_payable')
        order = self.order(self.oid)
        self.assertEqual(order.order_status, 'CANCELED')
        self.assertIsNone(order.paypal_attempt_id)

    def test_begin_wins_the_lock_first_cancel_refuses(self):
        attempt = uuid.uuid4()

        def mark():
            OrderInfo.objects.filter(pk=self.oid).update(paypal_attempt_id=attempt)
        holder = Holder(self.oid, action=mark)
        results = {}
        t = run_in_thread(lambda: self.api().delete('/api/order/cancel_pending/%d' % self.oid),
                          results, 'cancel')
        self.blocked_for()
        self.assertTrue(t.is_alive())
        holder.finish()
        t.join(15)
        self.assertEqual(results['cancel'].status_code, 409)
        order = self.order(self.oid)
        self.assertEqual(order.order_status, 'PROCESSING')
        self.assertEqual(CompleteSet.objects.filter(order=order).count(), 1)

    def test_real_begin_and_cancel_race_never_both_succeed(self):
        for _ in range(6):
            data = self.pending()
            oid = data['order_id']
            barrier = threading.Barrier(2)
            results = {}

            def do_begin():
                barrier.wait(5)
                return self.begin(oid, client=self.api())[1]

            def do_cancel():
                barrier.wait(5)
                return self.api().delete('/api/order/cancel_pending/%d' % oid)
            ts = [run_in_thread(do_begin, results, 'begin'),
                  run_in_thread(do_cancel, results, 'cancel')]
            for t in ts:
                t.join(20)
            order = self.order(oid)
            begin_ok = results['begin'].status_code == 200
            cancel_ok = results['cancel'].status_code == 204
            self.assertNotEqual(begin_ok, cancel_ok, (results['begin'].status_code,
                                                     results['cancel'].status_code))
            if begin_ok:
                self.assertIsNotNone(order.paypal_attempt_id)
                self.assertEqual(order.order_status, 'PROCESSING')
                self.assertEqual(CompleteSet.objects.filter(order=order).count(), 1)
            else:
                self.assertEqual(order.order_status, 'CANCELED')
                self.assertIsNone(order.paypal_attempt_id)

    def test_begin_versus_cart_item_delete_never_loses_a_protected_item(self):
        for _ in range(6):
            data = self.pending()
            oid, cs_id = data['order_id'], data['complete_set_ids'][0]
            barrier = threading.Barrier(2)
            results = {}

            def do_begin():
                barrier.wait(5)
                return self.begin(oid, client=self.api())[1]

            def do_delete():
                barrier.wait(5)
                return self.api().delete('/api/order/deletecompleteset/%d' % cs_id)
            ts = [run_in_thread(do_begin, results, 'begin'),
                  run_in_thread(do_delete, results, 'delete')]
            for t in ts:
                t.join(20)
            order = self.order(oid)
            if order.paypal_attempt_id:
                self.assertEqual(results['delete'].status_code, 409)
                self.assertTrue(CompleteSet.objects.filter(pk=cs_id, order=order).exists())
            else:
                self.assertEqual(results['delete'].status_code, 204)
                self.assertEqual(results['begin'].status_code, 409)

    # -- attach races ------------------------------------------------------
    def test_two_simultaneous_attachments_with_different_ids_one_wins(self):
        attempt, _ = self.begin(self.oid)
        barrier = threading.Barrier(2)

        def fetch(pid):
            barrier.wait(10)               # both fetched PayPal before either locks
            return pp_order(self.total, self.number, pid=pid)
        results = {}

        def attach(pid):
            with mock.patch(FETCH, side_effect=fetch):
                return self.api().post('/api/order/attach_paypal_order', {
                    'order_id': self.oid, 'attempt_id': attempt, 'paypal_order_id': pid},
                    format='json')
        # (mock.patch is process-global: patch once around both threads instead)
        with mock.patch(FETCH, side_effect=fetch):
            def go(pid):
                return self.api().post('/api/order/attach_paypal_order', {
                    'order_id': self.oid, 'attempt_id': attempt, 'paypal_order_id': pid},
                    format='json')
            ts = [run_in_thread(lambda: go('PP-AAAAA'), results, 'a'),
                  run_in_thread(lambda: go('PP-BBBBB'), results, 'b')]
            for t in ts:
                t.join(20)
        codes = sorted(r.status_code for r in results.values())
        self.assertEqual(codes, [200, 409], results)
        winner = 'PP-AAAAA' if results['a'].status_code == 200 else 'PP-BBBBB'
        self.assertEqual(self.order(self.oid).paypal_order_id, winner)
        loser = results['b'] if winner == 'PP-AAAAA' else results['a']
        self.assertEqual(loser.data['code'], 'paypal_attempt_mismatch')

    def test_attach_versus_cancellation(self):
        attempt, _ = self.begin(self.oid)
        # Cancel path holding the lock: attach fetched PayPal, then waits, then must see state.
        holder = Holder(self.oid)
        results = {}
        with mock.patch(FETCH, return_value=pp_order(self.total, self.number)):
            t = run_in_thread(lambda: self.api().post('/api/order/attach_paypal_order', {
                'order_id': self.oid, 'attempt_id': attempt,
                'paypal_order_id': 'PP-TEST-1'}, format='json'), results, 'attach')
            self.blocked_for()
            self.assertTrue(t.is_alive())
            # a cancel attempted meanwhile is refused (marker) and the attach completes after
            holder.finish()
            t.join(15)
        self.assertEqual(results['attach'].status_code, 200)
        res = self.api().delete('/api/order/cancel_pending/%d' % self.oid)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.order(self.oid).paypal_order_id, 'PP-TEST-1')

    def test_attach_versus_account_conversion(self):
        guest = self.guest_client()
        first = self.guest_pending(guest)
        attempt, _ = self.begin(first['order_id'], client=guest,
                                path='begin_paypal_attempt_guest')

        def convert():
            OrderInfo.objects.filter(pk=first['order_id']).update(customer=self.user)
        holder = Holder(first['order_id'], action=convert)
        results = {}
        with mock.patch(FETCH, return_value=pp_order(first['total_amount'], first['order_number'])):
            t = run_in_thread(lambda: guest.post('/api/order/attach_paypal_order_guest', {
                'order_id': first['order_id'], 'attempt_id': attempt,
                'paypal_order_id': 'PP-TEST-1'}, format='json'), results, 'attach')
            self.blocked_for()
            holder.finish()
            t.join(15)
        self.assertEqual(results['attach'].status_code, 404)
        self.assertEqual(self.order(first['order_id']).paypal_order_id, '')

    # -- settlement races --------------------------------------------------
    def test_webhook_versus_browser_confirmation_settle_once(self):
        paypal = pp_order(self.total, self.number, status='COMPLETED')
        barrier = threading.Barrier(2)

        def fetch(_pid):
            barrier.wait(10)
            return paypal
        results = {}
        with mock.patch(FETCH, side_effect=fetch):
            ts = [
                run_in_thread(lambda: payments.settle_order_payment(
                    {'pk': self.oid}, 'PP-TEST-1', require_binding=True, source='webhook'),
                    results, 'webhook'),
                run_in_thread(lambda: payments.settle_order_payment(
                    {'pk': self.oid, 'customer': self.user}, 'PP-TEST-1', source='browser'),
                    results, 'browser'),
            ]
            for t in ts:
                t.join(20)
        outcomes = sorted(r.outcome for r in results.values())
        self.assertEqual(outcomes, ['already_paid', 'paid'], results)
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)
        self.assertEqual(self.order(self.oid).payment_status, 'PAID')

    def test_reconcile_versus_webhook_settle_once(self):
        paypal = pp_order(self.total, self.number, status='COMPLETED')
        barrier = threading.Barrier(2)

        def fetch(_pid):
            barrier.wait(10)
            return paypal
        results = {}
        with mock.patch(FETCH, side_effect=fetch):
            ts = [run_in_thread(lambda k=k: payments.settle_order_payment(
                {'pk': self.oid}, 'PP-TEST-1', require_binding=True, source=k),
                results, k) for k in ('webhook', 'reconcile')]
            for t in ts:
                t.join(20)
        self.assertEqual(sorted(r.outcome for r in results.values()), ['already_paid', 'paid'])
        self.assertEqual(OrderPayment.objects.filter(order_id=self.oid).count(), 1)

    def test_last_coupon_use_two_concurrent_settlements(self):
        coupon = Coupon.objects.create(code='RACE1', online=True, usage_limit_total=1)
        a = self.pending(coupon_code='RACE1')
        b = self.pending(coupon_code='RACE1')
        barrier = threading.Barrier(2)
        papers = {
            'PP-AAAAA': pp_order(a['total_amount'], a['order_number'], pid='PP-AAAAA',
                                 status='COMPLETED', capture_id='CAP-A'),
            'PP-BBBBB': pp_order(b['total_amount'], b['order_number'], pid='PP-BBBBB',
                                 status='COMPLETED', capture_id='CAP-B'),
        }

        def fetch(pid):
            barrier.wait(10)
            return papers[pid]
        results = {}
        with mock.patch(FETCH, side_effect=fetch):
            ts = [run_in_thread(lambda: payments.settle_order_payment(
                      {'pk': a['order_id']}, 'PP-AAAAA'), results, 'a'),
                  run_in_thread(lambda: payments.settle_order_payment(
                      {'pk': b['order_id']}, 'PP-BBBBB'), results, 'b')]
            for t in ts:
                t.join(20)
        self.assertEqual(sorted(r.outcome for r in results.values()), ['paid', 'review'])
        self.assertEqual(CouponRedemption.objects.filter(coupon=coupon).count(), 1)
        loser = a if results['a'].outcome == 'review' else b
        order = self.order(loser['order_id'])
        self.assertTrue(order.needs_review)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)

    # -- address races -----------------------------------------------------
    def test_saved_address_deleted_while_checkout_waits_creates_no_dangling_order(self):
        cs = self.make_set()
        address_id = self.address.id
        ready, release, done = threading.Event(), threading.Event(), {}

        def hold_and_delete():
            try:
                with transaction.atomic():
                    Address.objects.select_for_update().get(pk=address_id)
                    ready.set()
                    release.wait(10)
                    Address.objects.filter(pk=address_id).delete()
            finally:
                ready.set()
                connections.close_all()
        h = threading.Thread(target=hold_and_delete, daemon=True)
        h.start()
        self.assertTrue(ready.wait(10))
        before = OrderInfo.objects.count()
        t = run_in_thread(lambda: self.api().post('/api/order/create_pending', {
            'complete_set_ids': [cs.id], 'address_id': address_id,
            'shipping_method': 'Priority Shipping', 'paypal_checkout_version': 2},
            format='json'), done, 'create')
        self.blocked_for()
        self.assertTrue(t.is_alive())
        release.set()
        h.join(15)
        t.join(15)
        self.assertEqual(done['create'].status_code, 400)       # address is gone
        self.assertEqual(OrderInfo.objects.count(), before)
        self.assertIsNone(CompleteSet.objects.get(pk=cs.pk).order_id)

    def test_saved_address_edit_waits_for_snapshot_then_order_keeps_old_values(self):
        cs = self.make_set()
        results = {}
        original_snapshot = __import__('Order.views', fromlist=['x'])._snapshot_order_address
        gate = threading.Event()

        def slow_snapshot(address):
            copy = original_snapshot(address)
            gate.set()
            time.sleep(0.8)          # edit arrives while the checkout holds the row lock
            return copy
        with mock.patch('Order.views._snapshot_order_address', side_effect=slow_snapshot):
            t = run_in_thread(lambda: self.api().post('/api/order/create_pending', {
                'complete_set_ids': [cs.id], 'address_id': self.address.id,
                'shipping_method': 'Priority Shipping', 'paypal_checkout_version': 2},
                format='json'), results, 'create')
            self.assertTrue(gate.wait(10))

            def edit():
                with transaction.atomic():
                    row = Address.objects.select_for_update().get(pk=self.address.id)
                    row.city = 'Edited'
                    row.save()
            e = run_in_thread(edit, results, 'edit')
            t.join(20)
            e.join(20)
        self.assertEqual(results['create'].status_code, 201, results['create'].data)
        order = self.order(results['create'].data['order_id'])
        self.assertEqual(order.address.city, 'Austin')
        Address.objects.get(pk=self.address.id).refresh_from_db()
        self.assertEqual(Address.objects.get(pk=self.address.id).city, 'Edited')
