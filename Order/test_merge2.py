"""Merge of cart round 5 + checkout round 4, follow-ups from the Codex merge review:
(P1) a guest order recovered by the sign-in merge can be released by the account;
(P2) the recovery and the checkout cleanup take order rows before pair rows."""
import threading
import time
from unittest import mock

from django.core.cache import cache
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase

from Order import views as order_views
from Order.models import CompleteSet, OrderInfo
from Order.ownership import attach_for_account
from Order.test_add_idempotency import client, payload
from Order.test_fix4 import CREATE, GUEST_CART, SHARED_TOKEN, make_user
from Order.test_fix5 import BODY, PENDING, cart_of, merge_url
from Product.test_availability import make_frame


def forget_pending_id(guest_client):
    """The sign-in tab saved the session before the checkout tab wrote the id."""
    session = guest_client.session
    session.pop('guest_pending_order_id', None)
    session.save()


class RecoveredGuestOrderReleaseTests(TestCase):
    def setUp(self):
        cache.clear()
        make_frame('M2-1')
        self.a = make_user('m2a')
        self.b = make_user('m2b')
        self.guest = client(SHARED_TOKEN)
        self.pid = self.guest.post(CREATE, payload('M2-1'), format='json').data['id']
        self.guest.post(GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')
        res = self.guest.post(PENDING, {**BODY, 'complete_set_ids': [self.pid]}, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        self.oid = res.data['order_id']
        forget_pending_id(self.guest)
        self.acct = client(SHARED_TOKEN)
        self.acct.cookies = self.guest.cookies
        self.acct.force_login(self.a)
        self.assertEqual(self.acct.get(merge_url(self.a)).status_code, 200)

    def test_setup_recovered_the_pair_but_the_order_is_still_a_guest_order(self):
        row = CompleteSet.objects.get(pk=self.pid)
        self.assertEqual((row.created_by, row.order_id), (self.a, self.oid))
        self.assertIsNone(OrderInfo.objects.get(pk=self.oid).customer_id)

    def test_account_can_release_the_recovered_hold_and_check_out_again(self):
        res = self.acct.delete(f'/api/order/cancel_pending/{self.oid}')
        self.assertEqual(res.status_code, 204, res.content)
        order = OrderInfo.objects.get(pk=self.oid)
        self.assertEqual(order.order_status, 'CANCELED')
        self.assertIsNone(CompleteSet.objects.get(pk=self.pid).order_id)
        again = self.acct.post('/api/order/create_pending', {'paypal_checkout_version': 2, 
            **BODY, 'complete_set_ids': [self.pid]}, format='json')
        self.assertEqual(again.status_code, 201, again.content)

    def test_a_stranger_cannot_release_it(self):
        other = client(None)
        other.force_authenticate(self.b)
        self.assertEqual(other.delete(f'/api/order/cancel_pending/{self.oid}').status_code, 404)
        self.assertEqual(OrderInfo.objects.get(pk=self.oid).order_status, order_status_pending())

    def test_a_guest_order_nobody_claimed_is_not_releasable_by_an_account(self):
        # a different guest order: its pair was never claimed by this account
        make_frame('M2-2')
        g2 = client('another-browser-token')
        pid2 = g2.post(CREATE, payload('M2-2'), format='json').data['id']
        g2.post(GUEST_CART, {'action': 'add', 'complete_set_id': pid2}, format='json')
        oid2 = g2.post(PENDING, {**BODY, 'complete_set_ids': [pid2]}, format='json').data['order_id']
        self.assertEqual(self.acct.delete(f'/api/order/cancel_pending/{oid2}').status_code, 404)
        self.assertEqual(CompleteSet.objects.get(pk=pid2).order_id, oid2)

    def test_payment_in_flight_still_blocks_the_release(self):
        with mock.patch.object(order_views.payments, 'cancellation_block_reason', return_value='ATTACHED'):
            res = self.acct.delete(f'/api/order/cancel_pending/{self.oid}')
        self.assertEqual((res.status_code, res.data['code']), (409, 'payment_in_progress'))
        self.assertEqual(CompleteSet.objects.get(pk=self.pid).order_id, self.oid)

    def test_a_paid_order_is_not_found(self):
        OrderInfo.objects.filter(pk=self.oid).update(payment_status='PAID')
        self.assertEqual(self.acct.delete(f'/api/order/cancel_pending/{self.oid}').status_code, 404)


def order_status_pending():
    return OrderInfo._meta.get_field('order_status').default


class RecoveryAndCleanupLockOrderTests(TransactionTestCase):
    """Two real transactions: a checkout cleanup (order row, then its pair rows)
    against the sign-in recovery (attach_for_account). They must queue, not deadlock."""

    def setUp(self):
        cache.clear()
        make_frame('M2-3')
        self.a = make_user('m2c')
        self.guest = client(SHARED_TOKEN)
        self.pid = self.guest.post(CREATE, payload('M2-3'), format='json').data['id']
        self.guest.post(GUEST_CART, {'action': 'add', 'complete_set_id': self.pid}, format='json')
        res = self.guest.post(PENDING, {**BODY, 'complete_set_ids': [self.pid]}, format='json')
        self.assertEqual(res.status_code, 201, res.content)
        self.oid = res.data['order_id']
        self.cart_id = OrderInfo.objects.get(pk=self.oid).guest_cart_ref
        self.assertTrue(self.cart_id)

    def test_recovery_and_cleanup_do_not_deadlock(self):
        order_locked = threading.Event()
        errors = {}

        def cleanup():          # what _cancel_orders does: order row first, pairs after
            try:
                with transaction.atomic():
                    list(OrderInfo.objects.select_for_update().filter(pk=self.oid))
                    order_locked.set()
                    time.sleep(2.5)     # longer than PostgreSQL's deadlock_timeout (1s)
                    list(CompleteSet.objects.select_for_update().filter(order_id=self.oid))
            except Exception as exc:    # noqa: BLE001
                errors['cleanup'] = exc
            finally:
                connection.close()

        def recovery():
            try:
                order_locked.wait(10)
                with transaction.atomic():
                    attach_for_account(self.a, [self.pid], recover_cart_id=self.cart_id)
            except Exception as exc:    # noqa: BLE001
                errors['recovery'] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=cleanup), threading.Thread(target=recovery)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, {})
        self.assertEqual(CompleteSet.objects.get(pk=self.pid).created_by, self.a)
