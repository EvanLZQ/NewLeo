"""Admin-configurable coupon rules: enforcement at checkout and at payment.

Covers: valid_from / expire_date (Toronto calendar days), minimum order amount,
discount cap, total and per-customer usage limits counted only on PAID orders,
exhausted-at-payment -> needs_review, BOGO regression, existing-coupon
defaults, the personal-coupon listing leak.
"""
import datetime
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from General import coupon_rules
from General.coupon_testkit import CheckoutMixin, pay
from General.models import Coupon, CouponRedemption
from Order.models import OrderInfo, OrderPayment

UTC = datetime.timezone.utc


def mk(code='RULE', **kw):
    kw.setdefault('online', True)
    kw.setdefault('order_discount_type', 'Percentage')
    kw.setdefault('order_discount_amount', Decimal('10'))
    return Coupon.objects.create(code=code, **kw)


class SiteDateTests(TestCase):
    """expire_date / valid_from are Toronto calendar days, inclusive."""

    def test_site_today_uses_toronto_not_utc(self):
        # 03:00 UTC on Jan 1 is still 22:00 on Dec 31 in Toronto (EST, UTC-5).
        now = datetime.datetime(2027, 1, 1, 3, 0, tzinfo=UTC)
        self.assertEqual(coupon_rules.site_today(now), datetime.date(2026, 12, 31))

    def test_last_day_inclusive_through_toronto_evening(self):
        c = mk(expire_date=datetime.date(2026, 12, 31))
        # Dec 31 22:00 Toronto (= Jan 1 03:00 UTC): still valid.
        coupon_rules.check_coupon(c, None, None, now=datetime.datetime(2027, 1, 1, 3, 0, tzinfo=UTC))

    def test_expired_after_toronto_midnight(self):
        c = mk(expire_date=datetime.date(2026, 12, 31))
        with self.assertRaises(coupon_rules.CouponRuleError) as cm:
            coupon_rules.check_coupon(
                c, None, None, now=datetime.datetime(2027, 1, 1, 5, 30, tzinfo=UTC))
        self.assertEqual(cm.exception.code, 'coupon_expired')

    def test_valid_from_not_started_until_toronto_midnight(self):
        c = mk(valid_from=datetime.date(2027, 1, 1))
        with self.assertRaises(coupon_rules.CouponRuleError) as cm:
            # Jan 1 04:00 UTC = Dec 31 23:00 Toronto
            coupon_rules.check_coupon(
                c, None, None, now=datetime.datetime(2027, 1, 1, 4, 0, tzinfo=UTC))
        self.assertEqual(cm.exception.code, 'coupon_not_started')
        coupon_rules.check_coupon(
            c, None, None, now=datetime.datetime(2027, 1, 1, 5, 0, tzinfo=UTC))

    def test_summer_offset_edt(self):
        # July: UTC-4. 03:30 UTC Jul 2 = 23:30 Jul 1 Toronto.
        now = datetime.datetime(2027, 7, 2, 3, 30, tzinfo=UTC)
        self.assertEqual(coupon_rules.site_today(now), datetime.date(2027, 7, 1))


class ExistingCouponDefaultsTests(CheckoutMixin, TestCase):
    """A coupon that predates the new fields behaves exactly as before."""

    def test_new_fields_default_to_no_restriction(self):
        c = Coupon.objects.create(code='OLD', online=True)
        self.assertIsNone(c.valid_from)
        self.assertIsNone(c.min_order_amount)
        self.assertIsNone(c.max_discount_amount)
        self.assertIsNone(c.usage_limit_total)
        self.assertIsNone(c.usage_limit_per_customer)
        self.assertFalse(c.stackable_with_bogo)

    def test_welcome_settings_seeded_with_agreed_defaults(self):
        from General.models import WelcomeCouponSettings
        cfg = WelcomeCouponSettings.objects.get(pk=1)  # data migration
        self.assertTrue(cfg.is_enabled)
        self.assertEqual(cfg.discount_percent, Decimal('50.00'))
        self.assertEqual(cfg.validity_days, 30)
        self.assertEqual(cfg.scope, 'order')
        self.assertFalse(cfg.stackable_with_bogo)
        self.assertTrue(cfg.send_email)
        self.assertIsNone(cfg.min_order_amount)
        self.assertIsNone(cfg.max_discount_amount)

    def test_unlimited_coupon_can_be_paid_many_times(self):
        mk('MULTI', order_discount_amount=Decimal('10'))
        user, client, address = self.make_user('many@example.com')
        for _ in range(3):
            res = self.pending(user, client, address, 100, code='MULTI')
            self.assertEqual(res.status_code, 201, res.data)
            pay(OrderInfo.objects.get(pk=res.data['order_id']))
        self.assertEqual(CouponRedemption.objects.filter(coupon__code='MULTI').count(), 3)

    def test_validate_coupon_still_generic_for_unknown_and_inactive(self):
        mk('OFF', online=False)
        user, client, address = self.make_user('gen@example.com')
        for code in ('OFF', 'NOPE'):
            res = client.post('/api/order/validate_coupon', {'code': code, 'complete_set_ids': []},
                              format='json')
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.data['code'], 'invalid_coupon')


class CheckoutRuleTests(CheckoutMixin, TestCase):
    def setUp(self):
        self.user, self.client, self.address = self.make_user('rules@example.com')

    def _validate(self, code, sets, **extra):
        body = {'code': code, 'complete_set_ids': [s.id for s in sets]}
        body.update(extra)
        return self.client.post('/api/order/validate_coupon', body, format='json')

    # -- dates ---------------------------------------------------------------
    def test_future_valid_from_rejected(self):
        mk('FUT', valid_from=coupon_rules.site_today() + datetime.timedelta(days=2))
        res = self.pending(self.user, self.client, self.address, 100, code='FUT')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'coupon_not_started')

    def test_expired_rejected_and_today_accepted(self):
        today = coupon_rules.site_today()
        mk('EXP', expire_date=today - datetime.timedelta(days=1))
        mk('LAST', expire_date=today)
        res = self.pending(self.user, self.client, self.address, 100, code='EXP')
        self.assertEqual((res.status_code, res.data['code']), (400, 'coupon_expired'))
        res = self.pending(self.user, self.client, self.address, 100, code='LAST')
        self.assertEqual(res.status_code, 201, res.data)

    # -- minimum order -------------------------------------------------------
    def test_min_order_below_equal_above(self):
        mk('MIN', min_order_amount=Decimal('100.00'))
        res = self.pending(self.user, self.client, self.address, '99.99', code='MIN')
        self.assertEqual((res.status_code, res.data['code']), (400, 'coupon_min_order'))
        self.assertEqual(res.data['min_order_amount'], '100.00')
        self.assertEqual(self.order_count(), 0)  # nothing was created
        res = self.pending(self.user, self.client, self.address, '100.00', code='MIN')
        self.assertEqual(res.status_code, 201, res.data)
        res = self.pending(self.user, self.client, self.address, '150.00', code='MIN')
        self.assertEqual(res.status_code, 201, res.data)

    def order_count(self):
        return OrderInfo.objects.count()

    def test_min_order_is_pre_coupon_merchandise(self):
        # 100 frame, 50% coupon, min 80: base is the 100 merchandise, not the 50 after discount.
        mk('MIN80', min_order_amount=Decimal('80'), order_discount_amount=Decimal('50'))
        res = self.pending(self.user, self.client, self.address, 100, code='MIN80')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['sub_total'], '50.00')

    def test_validate_coupon_enforces_min_order(self):
        mk('MINV', min_order_amount=Decimal('100'))
        cs = self.user_set(self.user, 60)
        res = self._validate('MINV', [cs])
        self.assertEqual((res.status_code, res.data['code']), (400, 'coupon_min_order'))
        cs2 = self.user_set(self.user, 60)
        res = self._validate('MINV', [cs, cs2])
        self.assertEqual(res.status_code, 200, res.data)

    def test_guest_min_order(self):
        mk('GMIN', min_order_amount=Decimal('100'))
        res = self.guest_pending('g@example.com', 50, code='GMIN')
        self.assertEqual((res.status_code, res.data['code']), (400, 'coupon_min_order'))
        res = self.guest_pending('g@example.com', 120, code='GMIN')
        self.assertEqual(res.status_code, 201, res.data)

    # -- cap -----------------------------------------------------------------
    def test_cap_clamps_percentage_order_discount(self):
        mk('CAP', order_discount_amount=Decimal('50'), max_discount_amount=Decimal('20'))
        res = self.pending(self.user, self.client, self.address, 100, code='CAP')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['sub_total'], '80.00')  # 100 - cap(20), not 50
        self.assertEqual(res.data['discount_amount'], '20.00')

    def test_cap_not_reached_changes_nothing(self):
        mk('CAPHI', order_discount_amount=Decimal('50'), max_discount_amount=Decimal('500'))
        res = self.pending(self.user, self.client, self.address, 100, code='CAPHI')
        self.assertEqual(res.data['sub_total'], '50.00')

    def test_cap_covers_frame_and_amount_types(self):
        mk('CAPF', frame_discount_type='Percentage', frame_discount_amount=Decimal('50'),
           order_discount_amount=0, max_discount_amount=Decimal('10'))
        res = self.pending(self.user, self.client, self.address, 100, code='CAPF')
        self.assertEqual(res.data['sub_total'], '90.00')
        mk('CAPA', order_discount_type='Amount', order_discount_amount=Decimal('40'),
           max_discount_amount=Decimal('25'))
        res = self.pending(self.user, self.client, self.address, 100, code='CAPA')
        self.assertEqual(res.data['sub_total'], '75.00')

    def test_cap_excludes_shipping_discount(self):
        # Canada, $20 item (< free-shipping threshold): shipping 8.95 100% off.
        # Cap 5 limits merchandise discount only; shipping discount still full.
        mk('CAPS', order_discount_amount=Decimal('50'),
           shipping_discount_type='Percentage', shipping_discount_amount=Decimal('100'),
           max_discount_amount=Decimal('5'))
        from General.models import Address
        from Order.tests import _address_fields
        ca = Address.objects.create(customer=self.user, **_address_fields(
            country='Canada', province_state='Ontario (ON)', city='Toronto', post_code='M5V 2T6'))
        sets = [self.user_set(self.user, 20)]
        res = self.client.post('/api/order/create_pending', {'paypal_checkout_version': 2, 
            'complete_set_ids': [sets[0].id], 'address_id': ca.id,
            'shipping_method': 'Priority Shipping', 'country': 'Canada', 'email': '',
            'coupon_code': 'CAPS'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['sub_total'], '15.00')       # 20 - cap 5
        self.assertEqual(res.data['shipping_cost'], '0.00')    # shipping discount unaffected
        self.assertEqual(res.data['discount_amount'], '13.95')  # 5 + 8.95

    def test_preview_matches_created_order_with_cap(self):
        mk('CAPP', order_discount_amount=Decimal('50'), max_discount_amount=Decimal('20'))
        cs = self.user_set(self.user, 100)
        prev = self._validate('CAPP', [cs])
        self.assertEqual(prev.status_code, 200, prev.data)
        self.assertEqual(prev.data['discount_amount'], '20.00')
        res = self.pending(self.user, self.client, self.address, 100, code='CAPP', sets=[cs])
        self.assertEqual(res.data['discount_amount'], prev.data['discount_amount'])

    def test_payment_recheck_accepts_capped_total(self):
        # settlement recomputes totals; the cap must not make it drift.
        mk('CAPR', order_discount_amount=Decimal('50'), max_discount_amount=Decimal('20'))
        res = self.pending(self.user, self.client, self.address, 100, code='CAPR')
        pay(self.order_of(res))
        order = self.order_of(res)
        self.assertEqual(order.payment_status, 'PAID')
        self.assertFalse(order.needs_review)


class UsageLimitTests(CheckoutMixin, TestCase):
    def setUp(self):
        self.user, self.client, self.address = self.make_user('use1@example.com')

    def _order(self, code, price=100, who=None):
        user, client, address = who or (self.user, self.client, self.address)
        res = self.pending(user, client, address, price, code=code)
        self.assertEqual(res.status_code, 201, res.data)
        return self.order_of(res)

    def test_pending_and_cancelled_orders_do_not_consume(self):
        c = mk('PEND', usage_limit_total=1)
        o = self._order('PEND')
        self.assertEqual(CouponRedemption.objects.count(), 0)
        r = self.client.delete('/api/order/cancel_pending/%d' % o.pk)
        self.assertIn(r.status_code, (200, 204))
        self.assertEqual(CouponRedemption.objects.count(), 0)
        self._order('PEND')  # still allowed
        self.assertEqual(c.redemptions.count(), 0)

    def test_paid_order_consumes_exactly_once_and_is_idempotent(self):
        c = mk('ONCE', usage_limit_total=2)
        o = self._order('ONCE')
        pay(o)
        self.assertEqual(o.payment_status, 'PAID')
        rows = CouponRedemption.objects.filter(order=o)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows[0].email, 'use1@example.com')
        self.assertEqual(rows[0].customer_id, self.user.pk)
        # settling again (webhook + browser) is the already-paid path: no second row
        pay(o)
        self.assertEqual(CouponRedemption.objects.filter(order=o).count(), 1)
        self.assertEqual(c.redemptions.count(), 1)

    def test_total_limit_blocks_after_n_paid(self):
        mk('TOT2', usage_limit_total=2)
        u2 = self.make_user('use2@example.com')
        u3 = self.make_user('use3@example.com')
        pay(self._order('TOT2'))
        pay(self._order('TOT2', who=u2))
        res = self.pending(*u3[:3], 100, code='TOT2')
        self.assertEqual((res.status_code, res.data['code']), (400, 'coupon_used_up'))

    def test_per_customer_limit_by_account(self):
        mk('PERC', usage_limit_per_customer=1)
        pay(self._order('PERC'))
        res = self.pending(self.user, self.client, self.address, 100, code='PERC')
        self.assertEqual((res.status_code, res.data['code']), (400, 'coupon_already_used'))
        other = self.make_user('someoneelse@example.com')
        res = self.pending(*other[:3], 100, code='PERC')
        self.assertEqual(res.status_code, 201, res.data)

    def test_per_customer_limit_by_email_for_guests_normalised(self):
        mk('GPER', usage_limit_per_customer=1)
        res = self.guest_pending('Guest@Example.com ', 100, code='GPER')
        self.assertEqual(res.status_code, 201, res.data)
        order = self.order_of(res)
        pay(order)
        self.assertEqual(CouponRedemption.objects.get(order=order).email, 'guest@example.com')
        res = self.guest_pending(' GUEST@example.com', 100, code='GPER')
        self.assertEqual((res.status_code, res.data['code']), (400, 'coupon_already_used'))
        res = self.guest_pending('different@example.com', 100, code='GPER')
        self.assertEqual(res.status_code, 201, res.data)

    def test_exhausted_at_payment_goes_to_needs_review_and_keeps_money(self):
        mk('RACE', usage_limit_total=1)
        u2 = self.make_user('use2@example.com')
        o1 = self._order('RACE')
        o2 = self._order('RACE', who=u2)   # both pass checkout: nothing is paid yet
        pay(o1)
        self.assertEqual(o1.payment_status, 'PAID')
        res = pay(o2)
        self.assertEqual(res.outcome, 'review')
        self.assertEqual(o2.payment_status, 'PROCESSING')
        self.assertTrue(o2.needs_review)
        self.assertIn('usage limit', o2.review_note)
        self.assertTrue(OrderPayment.objects.filter(order=o2).exists())  # payment recorded
        self.assertEqual(CouponRedemption.objects.filter(coupon__code='RACE').count(), 1)

    def test_per_customer_exhausted_at_payment(self):
        mk('RACE2', usage_limit_per_customer=1)
        o1 = self._order('RACE2')
        o2 = self._order('RACE2')  # different cart item; o1 is not stale, so both are pending
        self.assertNotEqual(o1.pk, o2.pk)
        self.assertNotEqual(OrderInfo.objects.get(pk=o1.pk).order_status, 'CANCELED')
        pay(o1)
        res = pay(o2)
        self.assertEqual(res.outcome, 'review')
        self.assertTrue(o2.needs_review)
        self.assertIn('per-customer', o2.review_note)
        self.assertEqual(CouponRedemption.objects.filter(coupon__code='RACE2').count(), 1)

    def test_bogo_winning_does_not_consume(self):
        from Order.test_bogo import _bogo_promo, _frame as bogo_frame
        from Order.models import CompleteSet
        promo = _bogo_promo()
        sets = []
        for i, price in enumerate((100, 90)):
            CheckoutMixin._n += 1
            f = bogo_frame('BGC-%d-%d' % (CheckoutMixin._n, i), Decimal(price))
            promo.productInstance.add(f)
            cs = CompleteSet.objects.create(frame=f)
            self.user.shopping_cart.eyeglasses_set.add(cs)
            sets.append(cs)
        mk('SMALL', order_discount_amount=Decimal('10'), usage_limit_total=1)  # 19 < 90 bogo
        res = self.pending(self.user, self.client, self.address, 0, code='SMALL', sets=sets)
        self.assertEqual(res.data['applied_discount'], 'bogo')
        o = self.order_of(res)
        self.assertIsNone(o.coupon_used_id)
        pay(o)
        self.assertEqual(CouponRedemption.objects.count(), 0)

    def test_refund_or_cancel_after_paid_keeps_the_use(self):
        mk('KEEP', usage_limit_total=1)
        o = self._order('KEEP')
        pay(o)
        OrderInfo.objects.filter(pk=o.pk).update(order_status='CANCELED')
        self.assertEqual(CouponRedemption.objects.count(), 1)


class BogoRegressionTests(CheckoutMixin, TestCase):
    """Coupon vs BOGO: bigger saving wins, tie goes to the coupon. The
    stackable_with_bogo flag is reserved and must not change any price."""

    def setUp(self):
        from Order.test_bogo import _bogo_promo
        self.promo = _bogo_promo()
        self.user, self.client, self.address = self.make_user('bogo@example.com')

    def _sets(self, prices):
        from Order.test_bogo import _frame as bogo_frame
        from Order.models import CompleteSet
        out = []
        for i, p in enumerate(prices):
            CheckoutMixin._n += 1
            f = bogo_frame('BR-%d-%d' % (CheckoutMixin._n, i), Decimal(p))
            self.promo.productInstance.add(f)
            cs = CompleteSet.objects.create(frame=f)
            self.user.shopping_cart.eyeglasses_set.add(cs)
            out.append(cs)
        return out

    def _run(self, flag, pct):
        results = []
        for f in (False, True):
            code = 'BR-%s-%s' % (pct, f)
            mk(code, order_discount_amount=Decimal(pct), stackable_with_bogo=f)
            sets = self._sets([100, 60])
            res = self.pending(self.user, self.client, self.address, 0, code=code, sets=sets)
            self.assertEqual(res.status_code, 201, res.data)
            results.append((res.data['applied_discount'], res.data['sub_total'],
                            res.data['total_amount']))
            self.client.delete('/api/order/cancel_pending/%d' % res.data['order_id'])
        return results

    def test_bogo_wins_same_with_and_without_flag(self):
        off, on = self._run(None, 10)   # coupon saves 16, bogo 60
        self.assertEqual(off[0], 'bogo')
        self.assertEqual(off, on)

    def test_coupon_wins_same_with_and_without_flag(self):
        off, on = self._run(None, 50)   # coupon saves 80, bogo 60
        self.assertEqual(off[0], 'coupon')
        self.assertEqual(off, on)

    def test_tie_goes_to_coupon(self):
        # BOGO 60 == 37.5% of 160 -> tie -> coupon
        off, on = self._run(None, Decimal('37.5'))
        self.assertEqual(off[0], 'coupon')
        self.assertEqual(off, on)


class PersonalCouponTests(CheckoutMixin, TestCase):
    """A welcome coupon only works for the subscriber's email."""

    def setUp(self):
        from General.models import NewsletterSubscriber
        self.coupon = mk('WELCOME-TEST1', usage_limit_total=1, usage_limit_per_customer=1)
        NewsletterSubscriber.objects.create(email='sub@example.com', coupon=self.coupon)

    def test_other_email_gets_generic_invalid(self):
        res = self.guest_pending('thief@example.com', 100, code='WELCOME-TEST1')
        self.assertEqual((res.status_code, res.data['code']), (400, 'invalid_coupon'))
        user, client, address = self.make_user('thief2@example.com')
        res = self.pending(user, client, address, 100, code='WELCOME-TEST1')
        self.assertEqual((res.status_code, res.data['code']), (400, 'invalid_coupon'))

    def test_subscriber_email_case_insensitive_guest_and_account(self):
        res = self.guest_pending('SUB@example.com', 100, code='welcome-test1')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['sub_total'], '90.00')

    def test_signed_in_subscriber(self):
        user, client, address = self.make_user('sub@example.com')
        res = self.pending(user, client, address, 100, code='WELCOME-TEST1')
        self.assertEqual(res.status_code, 201, res.data)

    def test_used_welcome_coupon_cannot_be_reused(self):
        res = self.guest_pending('sub@example.com', 100, code='WELCOME-TEST1')
        pay(self.order_of(res))
        res = self.guest_pending('sub@example.com', 100, code='WELCOME-TEST1')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'coupon_used_up')

    def test_preview_wrong_email_generic(self):
        user, client, address = self.make_user('x@example.com')
        res = client.post('/api/order/validate_coupon',
                          {'code': 'WELCOME-TEST1', 'complete_set_ids': []}, format='json')
        self.assertEqual(res.data['code'], 'invalid_coupon')

    def test_not_listed_in_my_coupons(self):
        user, client, address = self.make_user('lister@example.com')
        mk('PUBLIC1')
        res = client.get('/api/user/get_coupons')
        codes = [c['code'] for c in res.data]
        self.assertIn('PUBLIC1', codes)
        self.assertNotIn('WELCOME-TEST1', codes)

    def test_my_coupons_hides_not_yet_valid(self):
        user, client, address = self.make_user('lister2@example.com')
        mk('SOON', valid_from=coupon_rules.site_today() + datetime.timedelta(days=3))
        codes = [c['code'] for c in client.get('/api/user/get_coupons').data]
        self.assertNotIn('SOON', codes)


class CouponValidationTests(TestCase):
    def test_clean_rejects_bad_rules(self):
        from django.core.exceptions import ValidationError
        c = Coupon(code='BAD', valid_from=datetime.date(2027, 2, 1),
                   expire_date=datetime.date(2027, 1, 1))
        with self.assertRaises(ValidationError) as cm:
            c.full_clean()
        self.assertIn('valid_from', cm.exception.message_dict)
        c = Coupon(code='BAD2', order_discount_type='Percentage',
                   order_discount_amount=Decimal('150'), usage_limit_total=0)
        with self.assertRaises(ValidationError) as cm:
            c.full_clean()
        self.assertIn('order_discount_amount', cm.exception.message_dict)
        self.assertIn('usage_limit_total', cm.exception.message_dict)


class BackfillMigrationTests(CheckoutMixin, TestCase):
    def test_backfill_function_creates_one_row_per_paid_coupon_order(self):
        from importlib import import_module
        from django.apps import apps
        mod = import_module('General.migrations.0018_seed_welcome_settings_backfill_redemptions')
        user, client, address = self.make_user('bf@example.com')
        c = mk('BF')
        res = self.pending(user, client, address, 100, code='BF')
        o = OrderInfo.objects.get(pk=res.data['order_id'])
        OrderInfo.objects.filter(pk=o.pk).update(payment_status='PAID')
        mod.seed_and_backfill(apps, None)
        mod.seed_and_backfill(apps, None)  # idempotent
        self.assertEqual(CouponRedemption.objects.filter(coupon=c, order=o).count(), 1)
        self.assertEqual(CouponRedemption.objects.get(order=o).email, 'bf@example.com')
