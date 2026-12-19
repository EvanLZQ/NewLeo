"""Newsletter subscription -> one-time welcome coupon."""
import datetime
import threading
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from General import coupon_rules
from General.coupon_testkit import CheckoutMixin, pay
from General.models import Coupon, CouponRedemption, NewsletterSubscriber, WelcomeCouponSettings

URL = '/api/general/newsletter/subscribe'


def client():
    c = APIClient()
    c.defaults['HTTP_X_FORWARDED_PROTO'] = 'https'
    return c


class SubscribeFlowTests(TestCase):
    def post(self, email, c=None):
        return (c or client()).post(URL, {'email': email}, format='json')

    def test_new_subscriber_gets_coupon_with_agreed_defaults(self):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.post('  New@Example.COM ')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['status'], 'subscribed')
        cp = res.data['coupon']
        today = coupon_rules.site_today()
        self.assertEqual(cp['expires_at'], (today + datetime.timedelta(days=30)).isoformat())
        self.assertEqual(cp['valid_from'], today.isoformat())
        self.assertEqual(cp['discount_percent'], 50.0)
        self.assertEqual(cp['valid_days'], 30)
        self.assertIsNone(cp['min_order_amount'])
        self.assertTrue(cp['single_use'])
        self.assertTrue(cp['code'].startswith('WELCOME-'))
        sub = NewsletterSubscriber.objects.get(email='new@example.com')  # trimmed + lowercased
        coupon = sub.coupon
        self.assertEqual(coupon.code, cp['code'])
        self.assertTrue(coupon.online)
        self.assertEqual(coupon.order_discount_type, 'Percentage')
        self.assertEqual(coupon.order_discount_amount, Decimal('50'))
        self.assertEqual((coupon.frame_discount_amount, coupon.lens_discount_amount,
                          coupon.shipping_discount_amount), (0, 0, 0))
        self.assertEqual(coupon.usage_limit_total, 1)
        self.assertEqual(coupon.usage_limit_per_customer, 1)
        self.assertFalse(coupon.stackable_with_bogo)
        self.assertEqual(coupon.valid_customer.count(), 0)

    def test_case_variants_are_one_subscriber(self):
        r1 = self.post('A@x.com')
        r2 = self.post(' a@X.COM')
        self.assertEqual(r1.data['status'], 'subscribed')
        self.assertEqual(r2.data['status'], 'already_subscribed')
        self.assertNotIn('coupon', r2.data)
        self.assertEqual(NewsletterSubscriber.objects.count(), 1)
        self.assertEqual(Coupon.objects.count(), 1)

    def test_already_subscribed_gets_no_code_and_no_email(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.post('dup@example.com')
        self.assertEqual(len(mail.outbox), 1)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.post('dup@example.com')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['status'], 'already_subscribed')
        self.assertNotIn('coupon', res.data)
        self.assertNotIn('code', str(res.data).lower().replace('coupon_code', ''))  # no code leaked
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(Coupon.objects.count(), 1)

    def test_reactivated_subscriber_gets_no_second_coupon(self):
        self.post('back@example.com')
        NewsletterSubscriber.objects.filter(email='back@example.com').update(is_active=False)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.post('back@example.com')
        self.assertEqual(res.data['status'], 'already_subscribed')
        self.assertNotIn('coupon', res.data)
        self.assertTrue(NewsletterSubscriber.objects.get(email='back@example.com').is_active)
        self.assertEqual(Coupon.objects.count(), 1)

    def test_legacy_subscriber_without_coupon_is_not_backfilled(self):
        NewsletterSubscriber.objects.create(email='old@example.com')
        res = self.post('old@example.com')
        self.assertEqual(res.data['status'], 'already_subscribed')
        self.assertEqual(Coupon.objects.count(), 0)

    def test_invalid_email_unchanged(self):
        for bad in ('', 'nope', 123, None):
            res = client().post(URL, {'email': bad}, format='json')
            self.assertEqual(res.status_code, 400)
        self.assertEqual(Coupon.objects.count(), 0)

    def test_coupon_failure_rolls_back_subscription(self):
        with mock.patch('General.welcome_coupon.generate_code', side_effect=RuntimeError('boom')):
            c = client()
            c.raise_request_exception = False
            res = c.post(URL, {'email': 'fail@example.com'}, format='json')
        self.assertEqual(res.status_code, 500)
        self.assertFalse(NewsletterSubscriber.objects.filter(email='fail@example.com').exists())
        self.assertEqual(Coupon.objects.count(), 0)
        # retry works
        res = self.post('fail@example.com')
        self.assertEqual(res.data['status'], 'subscribed')

    def test_code_clash_is_retried(self):
        real = Coupon.objects.create(code='WELCOME-DUPLICAT', online=True)
        seq = iter(['WELCOME-DUPLICAT', 'WELCOME-FRESHONE'])
        with mock.patch('General.welcome_coupon.generate_code', side_effect=lambda p: next(seq)):
            res = self.post('clash@example.com')
        self.assertEqual(res.data['coupon']['code'], 'WELCOME-FRESHONE')
        self.assertTrue(Coupon.objects.filter(pk=real.pk).exists())

    def test_codes_are_unique_and_unambiguous(self):
        codes = {self.post('u%d@example.com' % i).data['coupon']['code'] for i in range(5)}
        self.assertEqual(len(codes), 5)
        for c in codes:
            self.assertRegex(c, r'^WELCOME-[A-HJKMNP-Z2-9]{8}$')


class WelcomeSettingsTests(TestCase):
    def post(self, email):
        return client().post(URL, {'email': email}, format='json')

    def test_settings_drive_new_coupons_not_old_ones(self):
        first = self.post('s1@example.com').data['coupon']
        cfg = WelcomeCouponSettings.load()
        cfg.discount_percent = Decimal('20')
        cfg.validity_days = 7
        cfg.min_order_amount = Decimal('60')
        cfg.max_discount_amount = Decimal('25')
        cfg.code_prefix = 'HELLO'
        cfg.save()
        second = self.post('s2@example.com').data['coupon']
        self.assertEqual(second['discount_percent'], 20.0)
        self.assertEqual(second['valid_days'], 7)
        self.assertEqual(second['min_order_amount'], '60.00')
        self.assertEqual(second['max_discount_amount'], '25.00')
        self.assertTrue(second['code'].startswith('HELLO-'))
        c2 = Coupon.objects.get(code=second['code'])
        self.assertEqual(c2.order_discount_amount, Decimal('20'))
        self.assertEqual(c2.min_order_amount, Decimal('60'))
        # the earlier coupon is untouched
        c1 = Coupon.objects.get(code=first['code'])
        self.assertEqual(c1.order_discount_amount, Decimal('50'))
        self.assertIsNone(c1.min_order_amount)

    def test_scope_frame_and_lens(self):
        cfg = WelcomeCouponSettings.load()
        cfg.scope = 'frame'
        cfg.save()
        c = Coupon.objects.get(code=self.post('f@example.com').data['coupon']['code'])
        self.assertEqual((c.frame_discount_amount, c.order_discount_amount), (Decimal('50'), 0))
        cfg.scope = 'lens'
        cfg.save()
        c = Coupon.objects.get(code=self.post('l@example.com').data['coupon']['code'])
        self.assertEqual((c.lens_discount_amount, c.order_discount_amount), (Decimal('50'), 0))

    def test_disabled_subscribes_without_coupon(self):
        cfg = WelcomeCouponSettings.load()
        cfg.is_enabled = False
        cfg.save()
        with self.captureOnCommitCallbacks(execute=True):
            res = self.post('off@example.com')
        self.assertEqual(res.data['status'], 'subscribed')
        self.assertIsNone(res.data['coupon'])
        self.assertEqual(Coupon.objects.count(), 0)
        self.assertTrue(NewsletterSubscriber.objects.filter(email='off@example.com').exists())
        self.assertEqual(len(mail.outbox), 1)   # old plain confirmation
        self.assertNotIn('code', mail.outbox[0].body.lower().split('subscribed')[0])

    def test_welcome_offer_endpoint(self):
        res = client().get('/api/general/welcome_offer')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['discount_percent'], 50.0)
        self.assertEqual(res.data['valid_days'], 30)
        self.assertTrue(res.data['enabled'])
        cfg = WelcomeCouponSettings.load()
        cfg.is_enabled = False
        cfg.save()
        self.assertFalse(client().get('/api/general/welcome_offer').data['enabled'])

    def test_singleton_save_forces_pk_1(self):
        WelcomeCouponSettings(is_enabled=False).save()
        self.assertEqual(WelcomeCouponSettings.objects.count(), 1)
        self.assertFalse(WelcomeCouponSettings.load().is_enabled)

    def test_clean_validation(self):
        from django.core.exceptions import ValidationError
        cfg = WelcomeCouponSettings.load()
        cfg.discount_percent = Decimal('0')
        cfg.code_prefix = 'bad prefix!'
        cfg.validity_days = 0
        with self.assertRaises(ValidationError) as cm:
            cfg.full_clean()
        self.assertEqual(
            set(cm.exception.message_dict), {'discount_percent', 'code_prefix', 'validity_days'})
        cfg.code_prefix = 'hello'
        cfg.discount_percent = Decimal('10')
        cfg.validity_days = 5
        cfg.full_clean()
        self.assertEqual(cfg.code_prefix, 'HELLO')


@override_settings(DEFAULT_FROM_EMAIL='Eyelovewear <noreply@eyelovewear.com>')
class WelcomeEmailTests(TestCase):
    def post(self, email):
        return client().post(URL, {'email': email}, format='json')

    def test_email_only_after_commit(self):
        with self.captureOnCommitCallbacks(execute=False) as cbs:
            self.post('commit@example.com')
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(len(cbs), 1)

    def test_email_content_sender_and_stamp(self):
        with self.captureOnCommitCallbacks(execute=True):
            res = self.post('mail@example.com')
        self.assertEqual(len(mail.outbox), 1)
        m = mail.outbox[0]
        self.assertEqual(m.from_email, 'Eyelovewear <noreply@eyelovewear.com>')
        self.assertEqual(m.reply_to, ['hello@eyelovewear.com'])
        self.assertEqual(m.to, ['mail@example.com'])
        code = res.data['coupon']['code']
        exp = datetime.date.fromisoformat(res.data['coupon']['expires_at'])
        expected_date = '%s %d, %d' % (exp.strftime('%B'), exp.day, exp.year)
        html = m.alternatives[0][0]
        for body in (m.body, html):
            self.assertIn(code, body)
            self.assertIn(expected_date, body)
            self.assertIn('50%', body)
        self.assertIn('50%', m.subject)
        sub = NewsletterSubscriber.objects.get(email='mail@example.com')
        self.assertIsNotNone(sub.coupon_emailed_at)

    def test_min_order_in_email(self):
        cfg = WelcomeCouponSettings.load()
        cfg.min_order_amount = Decimal('75')
        cfg.save()
        with self.captureOnCommitCallbacks(execute=True):
            self.post('min@example.com')
        self.assertIn('$75.00', mail.outbox[0].body)

    def test_send_email_off(self):
        cfg = WelcomeCouponSettings.load()
        cfg.send_email = False
        cfg.save()
        with self.captureOnCommitCallbacks(execute=True):
            res = self.post('quiet@example.com')
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(res.data['coupon']['email_queued'])
        self.assertIsNone(NewsletterSubscriber.objects.get(email='quiet@example.com').coupon_emailed_at)

    def test_mail_failure_does_not_break_response_or_stamp(self):
        with mock.patch('django.core.mail.EmailMultiAlternatives.send',
                        side_effect=RuntimeError('smtp down')):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.post('down@example.com')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['status'], 'subscribed')
        self.assertIsNotNone(res.data['coupon'])
        sub = NewsletterSubscriber.objects.get(email='down@example.com')
        self.assertIsNotNone(sub.coupon)
        self.assertIsNone(sub.coupon_emailed_at)


class SubscribeThrottleTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_per_email_throttle(self):
        c = client()
        statuses = [c.post(URL, {'email': 'spam@example.com'}, format='json').status_code
                    for _ in range(7)]
        self.assertEqual(statuses[:5], [200] * 5)
        self.assertEqual(statuses[5:], [429, 429])
        # another address from the same IP is not blocked by it
        self.assertEqual(c.post(URL, {'email': 'ok@example.com'}, format='json').status_code, 200)

    def test_per_ip_throttle_still_applies(self):
        c = client()
        codes = [c.post(URL, {'email': 'ip%d@example.com' % i}, format='json').status_code
                 for i in range(12)]
        self.assertEqual(codes[:10], [200] * 10)
        self.assertEqual(codes[10], 429)


class WelcomeCheckoutTests(CheckoutMixin, TestCase):
    """End to end: subscribe, use the code once, paid-only counting."""

    def setUp(self):
        cache.clear()

    def test_full_flow(self):
        code = client().post(URL, {'email': 'flow@example.com'}, format='json').data['coupon']['code']
        res = self.guest_pending('Flow@Example.com', 100, code=code)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['sub_total'], '50.00')
        order = self.order_of(res)
        self.assertEqual(CouponRedemption.objects.count(), 0)     # pending: not used
        pay(order)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertEqual(CouponRedemption.objects.filter(coupon__code=code).count(), 1)
        again = self.guest_pending('flow@example.com', 100, code=code)
        self.assertEqual(again.status_code, 400)

    def test_min_order_and_cap_from_settings(self):
        cfg = WelcomeCouponSettings.load()
        cfg.min_order_amount = Decimal('80')
        cfg.max_discount_amount = Decimal('30')
        cfg.save()
        code = client().post(URL, {'email': 'cfg@example.com'}, format='json').data['coupon']['code']
        res = self.guest_pending('cfg@example.com', 60, code=code)
        self.assertEqual(res.data['code'], 'coupon_min_order')
        res = self.guest_pending('cfg@example.com', 200, code=code)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['sub_total'], '170.00')   # 50% of 200 capped at 30


class ConcurrentSubscribeTests(TransactionTestCase):
    """Real DB transactions: double submit must mint exactly one coupon."""

    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def _run(self, emails):
        results = [None] * len(emails)
        barrier = threading.Barrier(len(emails))

        def work(i, email):
            try:
                c = client()
                barrier.wait(timeout=10)
                results[i] = c.post(URL, {'email': email}, format='json')
            finally:
                connection.close()

        threads = [threading.Thread(target=work, args=(i, e)) for i, e in enumerate(emails)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        return results

    def test_double_submit_same_email_one_coupon(self):
        results = self._run(['race@example.com'] * 2)
        statuses = sorted(r.data['status'] for r in results)
        self.assertEqual(statuses, ['already_subscribed', 'subscribed'])
        self.assertEqual(NewsletterSubscriber.objects.filter(email='race@example.com').count(), 1)
        self.assertEqual(Coupon.objects.count(), 1)
        self.assertEqual(NewsletterSubscriber.objects.get().coupon, Coupon.objects.get())
        for r in results:
            if r.data['status'] == 'already_subscribed':
                self.assertNotIn('coupon', r.data)

    def test_five_way_race_and_case_variants(self):
        results = self._run(['Race2@example.com', 'race2@example.com', ' RACE2@example.com',
                             'race2@Example.com', 'race2@example.com'])
        subscribed = [r for r in results if r.data['status'] == 'subscribed']
        self.assertEqual(len(subscribed), 1)
        self.assertEqual(Coupon.objects.count(), 1)
        self.assertEqual(NewsletterSubscriber.objects.count(), 1)

    def test_concurrent_settlement_of_last_use(self):
        """Two paid orders holding a 1-use coupon settle at once: one PAID, one needs_review."""
        mixin = CheckoutMixin()
        coupon = Coupon.objects.create(code='LASTONE', online=True,
                                       order_discount_amount=Decimal('10'), usage_limit_total=1)
        orders = []
        for i in range(2):
            u, c, a = mixin.make_user('last%d@example.com' % i)
            res = mixin.pending(u, c, a, 100, code='LASTONE')
            self.assertEqual(res.status_code, 201, res.data)
            orders.append(mixin.order_of(res))
        barrier = threading.Barrier(2)
        from General.coupon_testkit import paypal_for_total
        from Order import payments

        def work(o):
            try:
                barrier.wait(timeout=10)
                payments.settle_order_payment({'pk': o.pk}, 'PP-%d' % o.pk, source='test')
            finally:
                connection.close()

        with mock.patch('Order.payments._fetch_paypal_order',
                        side_effect=paypal_for_total(
                            orders[0].total_amount,
                            {'PP-%d' % o.pk: o.order_number for o in orders})):
            ts = [threading.Thread(target=work, args=(o,)) for o in orders]
            [t.start() for t in ts]
            [t.join(60) for t in ts]
        from Order.models import OrderInfo
        states = sorted(OrderInfo.objects.filter(pk__in=[o.pk for o in orders])
                        .values_list('payment_status', flat=True))
        self.assertEqual(states, ['PAID', 'PROCESSING'])
        self.assertEqual(coupon.redemptions.count(), 1)
