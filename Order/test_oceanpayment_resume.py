"""Resume of a failed Oceanpayment card attempt: GET oceanpayment/resume/<attempt>. FAKE data only."""
import uuid
from unittest import mock

from django.test import override_settings

from Order.models import CompleteSet, OrderInfo
from Order.test_oceanpayment import API, FAKE, Attempt, OceanBase


@override_settings(**FAKE)
class ResumeTests(OceanBase):
    def fail(self, attempt):
        Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.FAILED)

    def resume(self, attempt, client=None):
        return (client or self.client).get(API + 'resume/%s' % attempt.id)

    def test_failed_attempt_returns_the_same_orders_stored_snapshot(self):
        data, attempt, _ = self.prepared()
        self.fail(attempt)
        res = self.resume(attempt)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Cache-Control'], 'no-store')
        self.assertEqual((res.data['outcome'], res.data['retry_allowed']), ('failed', True))
        r = res.data['resume']
        order = OrderInfo.objects.get(pk=data['order_id'])
        self.assertEqual(r['order_id'], order.pk)
        self.assertEqual(r['total_amount'], str(order.total_amount))
        self.assertEqual(r['complete_set_ids'],
                         sorted(CompleteSet.objects.filter(order=order).values_list('pk', flat=True)))
        self.assertEqual(r['complete_set_ids'], data['complete_set_ids'])
        self.assertTrue(r['address']['address'])
        # nothing was released, cancelled or created
        order.refresh_from_db()
        self.assertEqual((order.payment_status, order.order_status), ('UNPAID', 'PROCESSING'))
        self.assertEqual(OrderInfo.objects.count(), 1)

    def test_no_resume_block_unless_retry_allowed(self):
        data, attempt, _ = self.prepared()
        for state in (Attempt.READY, Attempt.PENDING, Attempt.UNKNOWN, Attempt.REVIEW):
            Attempt.objects.filter(pk=attempt.pk).update(state=state)
            res = self.resume(attempt)
            self.assertEqual(res.status_code, 200)
            self.assertNotIn('resume', res.data, state)
            self.assertFalse(res.data['retry_allowed'], state)

    def test_no_resume_block_for_cancelled_review_or_paypal_marker(self):
        data, attempt, _ = self.prepared()
        self.fail(attempt)
        for change in ({'order_status': 'CANCELED'}, {'needs_review': True},
                       {'paypal_order_id': 'FAKEPAYPAL1'}, {'payment_status': 'PAID'}):
            OrderInfo.objects.filter(pk=data['order_id']).update(**change)
            res = self.resume(attempt)
            self.assertNotIn('resume', res.data, change)
            self.assertFalse(res.data['retry_allowed'], change)
            OrderInfo.objects.filter(pk=data['order_id']).update(
                order_status='PROCESSING', needs_review=False, paypal_order_id='',
                payment_status='UNPAID')

    def test_live_second_attempt_blocks_resume(self):
        data, attempt, _ = self.prepared()
        self.fail(attempt)
        with mock.patch('Order.payments.live_ocean_attempt_exists', return_value=True):
            self.assertNotIn('resume', self.resume(attempt).data)

    def test_ownership_is_enforced_and_nothing_leaks(self):
        data, attempt, _ = self.prepared()
        self.fail(attempt)
        stranger = self.guest_client()
        res = stranger.get(API + 'resume/%s' % attempt.id)
        self.assertEqual(res.status_code, 404)
        self.assertNotIn('address', res.content.decode())
        self.assertEqual(self.client.get(API + 'resume/%s' % uuid.uuid4()).status_code, 404)

    def test_guest_session_owns_its_own_resume_and_gets_its_email(self):
        guest = self.guest_client()
        gdata = self.guest_pending(guest)
        self.prepare(gdata['order_id'], client=guest)
        attempt = Attempt.objects.get(order_id=gdata['order_id'])
        self.fail(attempt)
        res = self.resume(attempt, client=guest)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['resume']['email'], 'guest@example.com')
        self.assertIs(res.data['resume']['is_guest'], True)
        self.assertEqual(res.data['resume']['order_id'], gdata['order_id'])
        # a signed-in account and another guest cannot read it
        self.assertEqual(self.client.get(API + 'resume/%s' % attempt.id).status_code, 404)
        self.assertEqual(self.guest_client().get(API + 'resume/%s' % attempt.id).status_code, 404)

    def test_member_resume_has_no_email_and_is_503_when_card_is_off(self):
        data, attempt, _ = self.prepared()
        self.fail(attempt)
        self.assertEqual(self.resume(attempt).data['resume']['email'], '')
        self.assertIs(self.resume(attempt).data['resume']['is_guest'], False)
        with override_settings(OCEANPAYMENT_ENABLED=False, OCEANPAYMENT_ACCOUNT=''):
            self.assertEqual(self.resume(attempt).status_code, 503)

    def test_resume_is_get_only_and_a_new_attempt_reuses_the_same_order(self):
        data, attempt, _ = self.prepared()
        self.fail(attempt)
        self.assertEqual(self.client.post(API + 'resume/%s' % attempt.id).status_code, 405)
        key, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 200, res.content)
        self.assertNotEqual(res.data['attempt_id'], str(attempt.id))
        self.assertEqual(Attempt.objects.get(pk=res.data['attempt_id']).order_id, data['order_id'])
        self.assertEqual(OrderInfo.objects.count(), 1)
