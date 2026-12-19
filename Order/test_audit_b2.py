"""Regression tests for audit batch 2 (backend, orders): P2-2, P2-4, P2-9,
P2-12, P2-13, P2-14, P3-5."""
import datetime
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from General.models import Address, Coupon
from Order.models import CompleteSet, OrderInfo
from Order.test_audit_fixes import FETCH, _Base, paypal_order
from Order.tests import _address_fields, _frame

import secrets as _secrets

# Throwaway credentials generated per run (no literal secrets in the repo).
TEST_PASSWORD = _secrets.token_urlsafe(16)


class _Throttled(_Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)


# ── P2-4: coupon codes cannot be told apart / enumerated ─────────────────────

from General.coupon_rules import site_today  # noqa: E402  (expiry is a Toronto calendar day)


class CouponEnumerationTests(_Throttled):
    def _validate(self, code, **extra):
        return APIClient().post('/api/order/validate_coupon', {'code': code, **extra}, format='json')

    def test_every_failure_is_the_same_answer(self):
        Coupon.objects.create(code='OFF', online=False)
        Coupon.objects.create(code='OLD', online=True,
                              expire_date=site_today() - datetime.timedelta(days=1))
        private = Coupon.objects.create(code='VIP', online=True)
        private.valid_customer.add(self.user)
        answers = {c: self._validate(c) for c in ('NOPE', 'OFF', 'OLD', 'VIP')}
        # Unknown, switched off and meant-for-someone-else are indistinguishable.
        # (An expired code now says so with its own `code`: it tells a caller
        # who already holds the code why it stopped working, nothing more.)
        generic = {c: r for c, r in answers.items() if c != 'OLD'}
        bodies = {(r.status_code, r.data['error'], r.data['code']) for r in generic.values()}
        self.assertEqual(len(bodies), 1, generic)
        self.assertEqual(next(iter(bodies))[0], 400)
        self.assertEqual((answers['OLD'].status_code, answers['OLD'].data['code']),
                         (400, 'coupon_expired'))

    def test_valid_code_still_works_and_empty_code_is_a_400(self):
        Coupon.objects.create(code='SAVE10', online=True)
        ok = self._validate('save10')
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.data['code'], 'SAVE10')
        self.assertEqual(self._validate('').status_code, 400)
        self.assertEqual(self._validate(123).status_code, 400)

    def test_create_pending_gives_the_same_answer_for_a_bad_code(self):
        res = self.pending(self.item(), coupon_code='NOPE')
        self.assertEqual((res.status_code, res.data['code']), (400, 'invalid_coupon'))

    def test_guessing_is_throttled_with_json_429(self):
        statuses = [self._validate('G%d' % i).status_code for i in range(12)]
        self.assertEqual(statuses[:10], [400] * 10)
        self.assertEqual(statuses[10], 429)
        res = self._validate('X')
        self.assertEqual(res.status_code, 429)
        self.assertIn('error', res.data)          # the storefront shows data.error
        self.assertTrue(res.has_header('Retry-After'))

    def test_bad_complete_set_ids_are_400_not_500(self):
        for bad in ('abc', {'a': 1}, [None], ['x'], [True]):
            res = self._validate('X', complete_set_ids=bad)
            self.assertEqual(res.status_code, 400, bad)


# ── P2-2: throttles that must exist, and the ones that must NOT ──────────────

class CheckoutThrottleTests(_Throttled):
    def test_create_pending_is_limited_per_account_but_generously(self):
        bad = {'complete_set_ids': 'nope'}
        codes = [self.client.post('/api/order/create_pending', bad, format='json').status_code
                 for _ in range(61)]
        self.assertEqual(set(codes[:60]), {400})
        self.assertEqual(codes[60], 429)

    def test_a_customer_with_a_captured_payment_is_never_throttled(self):
        cs = self.item()
        res = self.pending(cs)
        self.assertEqual(res.status_code, 201)
        # Burn the whole create_pending budget, then confirm: must still work.
        for _ in range(70):
            self.client.post('/api/order/create_pending', {'paypal_checkout_version': 2, 'complete_set_ids': 'x'}, format='json')
        # (confirm carries no throttle class; begin/attach have their own generous bucket)
        for _ in range(40):
            self.client.post('/api/order/attach_paypal_order', {}, format='json')
        done = self.confirm(res)
        self.assertEqual(done.status_code, 200, done.data)

    def test_confirm_endpoints_have_no_throttle_class(self):
        from Order import views
        for name in ('confirmPayment', 'confirmPaymentGuest', 'cancelPendingOrder'):
            view = getattr(views, name)
            self.assertEqual(getattr(view.cls, 'throttle_classes', []) and
                             [c for c in view.cls.throttle_classes
                              if c.__module__ == 'Leoptique.throttles'], [], name)

    def test_paypal_attempt_endpoints_have_their_own_generous_bucket(self):
        from Order import views
        for name in ('beginPaypalAttempt', 'beginPaypalAttemptGuest', 'attachPaypalOrder',
                     'attachPaypalOrderGuest', 'paypalAttemptStatus', 'paypalAttemptStatusGuest'):
            classes = [c for c in getattr(views, name).cls.throttle_classes
                       if c.__module__ == 'Leoptique.throttles']
            self.assertEqual([c.scope for c in classes], ['paypal_attempt'], name)
        from django.conf import settings
        rate = settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['paypal_attempt']
        self.assertGreaterEqual(int(rate.split('/')[0]), 100)

    def test_guest_create_pending_is_limited_per_ip(self):
        guest = APIClient()
        codes = [guest.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, }, format='json').status_code
                 for _ in range(61)]
        self.assertEqual(codes[60], 429)

    def test_different_ips_have_separate_buckets_and_the_last_hop_wins(self):
        guest = APIClient()
        for _ in range(60):
            guest.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, }, format='json',
                       HTTP_X_FORWARDED_FOR='9.9.9.9, 1.1.1.1')
        # A spoofed first hop does not reset the bucket...
        res = guest.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, }, format='json',
                         HTTP_X_FORWARDED_FOR='5.5.5.5, 1.1.1.1')
        self.assertEqual(res.status_code, 429)
        # ...another real client is unaffected.
        res = guest.post('/api/order/create_pending_guest', {'paypal_checkout_version': 2, }, format='json',
                         HTTP_X_FORWARDED_FOR='2.2.2.2')
        self.assertEqual(res.status_code, 400)

    def test_completeset_create_is_throttled_with_a_wide_margin(self):
        anon = APIClient()
        codes = [anon.post('/api/order/createcompleteset', {}, format='json').status_code
                 for _ in range(301)]
        self.assertEqual(set(codes[:300]), {400})
        self.assertEqual(codes[300], 429)


# ── P2-9: malformed input is a 4xx, never a 500 ──────────────────────────────

class MalformedInputTests(_Throttled):
    def test_createcompleteset_empty_and_odd_bodies(self):
        anon = APIClient()
        for body in ({}, {'frame': 'x'}, {'frame': {}}, {'frame': {'sku': 5}},
                     {'frame': {'sku': 'NOPE'}}, [], 'text'):
            res = anon.post('/api/order/createcompleteset', body, format='json')
            self.assertEqual(res.status_code, 400, (body, res.content))

    def test_createcompleteset_garbage_price_snapshot_does_not_500(self):
        frame = _frame('MAL-1', Decimal('50'))
        from Order.views import build_price_check
        cs = CompleteSet.objects.create(frame=frame)
        out = build_price_check({'sub_total': 'abc', 'frontend_price_snapshot': 'x'}, cs)
        self.assertIn('breakdown', out)
        out = build_price_check({'sub_total': 'nan', 'frontend_price_snapshot': {'frame': [1]}}, cs)
        self.assertIn('breakdown', out)

    def test_guest_create_pending_odd_shapes(self):
        guest = APIClient()
        good = {'complete_set_ids': [1], 'email': 'g@example.com',
                'address_data': _address_fields(), 'shipping_method': 'Priority Shipping'}
        variants = [
            {**good, 'address_data': 'a string'},
            {**good, 'address_data': {**_address_fields(), 'phone': 5551234}},
            {**good, 'address_data': {**_address_fields(), 'full_name': 'x' * 500}},
            {**good, 'email': 12345},
            {**good, 'email': 'e' * 400},
            {**good, 'complete_set_ids': 'abc'},
            {**good, 'complete_set_ids': [None]},
            {**good, 'coupon_code': 7},
            {**good, 'shipping_method': ['a']},
        ]
        for body in variants:
            res = guest.post('/api/order/create_pending_guest', {**body, 'paypal_checkout_version': 2}, format='json')
            self.assertEqual(res.status_code, 400, (body, res.content))

    def test_signed_in_create_pending_odd_shapes(self):
        for body in ({'complete_set_ids': 'abc'}, {'complete_set_ids': [None]},
                     {'complete_set_ids': [1], 'shipping_method': ['x']},
                     {'complete_set_ids': [1], 'coupon_code': {'a': 1}}):
            res = self.client.post('/api/order/create_pending', {**body, 'paypal_checkout_version': 2}, format='json')
            self.assertEqual(res.status_code, 400, (body, res.content))

    def test_guest_cart_junk_ids_are_ignored(self):
        guest = APIClient()
        for cid in ('abc', {'x': 1}, [1], 10 ** 30, True):
            res = guest.post('/api/order/guest_cart', {'action': 'add', 'complete_set_id': cid},
                             format='json')
            self.assertEqual(res.status_code, 200, cid)
            res = guest.post('/api/order/guest_cart', {'action': 'remove', 'complete_set_id': cid},
                             format='json')
            self.assertEqual(res.status_code, 200, cid)

    def test_order_creation_failure_does_not_leak_the_exception_text(self):
        cs = self.item()
        with mock.patch('Order.views.save_new_order', side_effect=RuntimeError('SECRET-DB-DETAIL')):
            res = self.pending(cs)
        self.assertEqual(res.status_code, 400)
        self.assertNotIn('SECRET', res.content.decode())
        self.assertIn('error', res.data)

    def test_confirm_email_failure_does_not_leak_text(self):
        from Order import payments
        _cs, order = self.paid_order()
        with mock.patch('Order.email_service.send_order_confirmation',
                        side_effect=RuntimeError('mailgun key abc')):
            sent, err = payments.finalize_paid_order(order)
        self.assertFalse(sent)
        self.assertNotIn('mailgun', err)

    def test_no_customer_email_in_info_logs(self):
        cs = self.item()
        res = self.pending(cs)
        with self.assertLogs('Order.email_service', level='INFO') as logs:
            self.confirm(res)
        self.assertNotIn('buyer@example.com', '\n'.join(logs.output))


# ── P2-12: the confirmation e-mail ───────────────────────────────────────────

class ConfirmationEmailTests(_Throttled):
    def _html(self, order):
        return render_to_string('email/order_confirmation.html', {
            'order': order, 'complete_sets': order.completeset_set.all(),
            'site_url': 'https://www.eyelovewear.com'})

    def test_discount_line_is_marked_as_already_included(self):
        _cs, order = self.paid_order()
        OrderInfo.objects.filter(pk=order.pk).update(discount=Decimal('20.00'))
        order.refresh_from_db()
        html = self._html(order)
        self.assertIn('after discount', html)
        self.assertIn('already included', html)
        self.assertNotIn('-$20.00', html)

    def test_no_discount_no_extra_wording(self):
        _cs, order = self.paid_order()
        html = self._html(order)
        self.assertNotIn('after discount', html)
        self.assertNotIn('already included', html)

    def test_prescription_without_nickname_never_says_none(self):
        from Prescription.models import PrescriptionInfo
        _cs, order = self.paid_order()
        rx = PrescriptionInfo.objects.create(customer=self.user, nickname=None)
        CompleteSet.objects.filter(order=order).update(prescription=rx)
        html = self._html(order)
        self.assertNotIn('Prescription:</strong> None', html)
        self.assertIn('Prescription:</strong> On file', html)
        PrescriptionInfo.objects.filter(pk=rx.pk).update(nickname='Mine')
        self.assertIn('Prescription:</strong> Mine', self._html(order))


# ── P2-13: blacklist ─────────────────────────────────────────────────────────

class BlacklistOrderTests(_Throttled):
    def test_blacklisted_customer_cannot_start_checkout(self):
        cs = self.item()
        type(self.user).objects.filter(pk=self.user.pk).update(in_blacklist=True)
        self.client.force_login(type(self.user).objects.get(pk=self.user.pk))
        res = self.pending(cs)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data['code'], 'account_blocked')
        self.assertFalse(OrderInfo.objects.filter(completeset=cs).exists())

    def test_a_payment_already_captured_is_still_settled_for_a_blacklisted_customer(self):
        cs = self.item()
        res = self.pending(cs)
        self.assertEqual(res.status_code, 201)
        type(self.user).objects.filter(pk=self.user.pk).update(in_blacklist=True)
        self.client.force_login(type(self.user).objects.get(pk=self.user.pk))
        done = self.confirm(res)
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(OrderInfo.objects.get(pk=res.data['order_id']).payment_status, 'PAID')

    def test_guest_checkout_with_a_blacklisted_email_is_blocked(self):
        type(self.user).objects.filter(pk=self.user.pk).update(in_blacklist=True)
        guest = APIClient()
        body = {'complete_set_ids': [1], 'email': 'BUYER@example.com',
                'address_data': _address_fields(), 'shipping_method': 'Priority Shipping'}
        res = guest.post('/api/order/create_pending_guest', {**body, 'paypal_checkout_version': 2}, format='json')
        self.assertEqual((res.status_code, res.data['code']), (403, 'account_blocked'))
        body['email'] = 'someone-else@example.com'
        res = guest.post('/api/order/create_pending_guest', {**body, 'paypal_checkout_version': 2}, format='json')
        self.assertNotEqual(res.data.get('code'), 'account_blocked')


# ── P3-5: order number uniqueness ────────────────────────────────────────────

class OrderNumberTests(_Throttled):
    def _order(self, number):
        o = OrderInfo(customer=self.user, email='a@b.co', order_number=number,
                      refound_amount=0, shipping_cost=0, sub_total=0, total_amount=0, comment='')
        o._skip_totals = True
        return o

    def test_database_rejects_a_duplicate_number(self):
        self._order('ELW-X-1').save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._order('ELW-X-1').save()

    def test_blank_numbers_are_exempt(self):
        self._order('').save()
        self._order('').save()

    def test_collision_is_retried_with_a_new_number(self):
        from Order.views import save_new_order
        self._order('ELW-TAKEN').save()
        numbers = iter(['ELW-TAKEN', 'ELW-TAKEN', 'ELW-FRESH'])
        with mock.patch('Order.views.generate_order_number', side_effect=lambda: next(numbers)):
            with transaction.atomic():           # the surrounding checkout transaction survives
                order = save_new_order(self._order('x'))
        self.assertEqual(order.order_number, 'ELW-FRESH')
        self.assertTrue(OrderInfo.objects.filter(order_number='ELW-FRESH').exists())

    def test_checkout_survives_a_collision(self):
        cs = self.item()
        OrderInfo.objects.create(customer=self.user, email='a@b.co', order_number='ELW-DUP',
                                 refound_amount=0, shipping_cost=0, sub_total=0, total_amount=0,
                                 comment='', order_status='CANCELED')
        numbers = iter(['ELW-DUP', 'ELW-OK-1'])
        with mock.patch('Order.views.generate_order_number', side_effect=lambda: next(numbers)):
            res = self.pending(cs)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['order_number'], 'ELW-OK-1')

    def test_wider_money_columns(self):
        order = self._order('ELW-BIG')
        order.refound_amount = Decimal('12345.67')
        order.shipping_cost = Decimal('2345.67')
        order.save()
        order.refresh_from_db()
        self.assertEqual(order.refound_amount, Decimal('12345.67'))

    def test_migration_refuses_to_run_over_duplicates(self):
        from importlib import import_module
        from django.apps import apps
        mod = import_module('Order.migrations.0031_order_number_unique_wider_amounts')
        with transaction.atomic():
            # Drop the constraint inside this transaction to fabricate duplicates.
            from django.db import connection
            with connection.cursor() as c:
                c.execute('DROP INDEX uniq_orderinfo_order_number')
            self._order('ELW-D').save()
            self._order('ELW-D').save()
            with self.assertRaises(RuntimeError) as ctx:
                mod.refuse_if_duplicate_order_numbers(apps, None)
            self.assertIn('ELW-D', str(ctx.exception))
            transaction.set_rollback(True)


# ── P2-14: stale pending orders ──────────────────────────────────────────────

class StalePendingOrderTests(_Throttled):
    def _stale(self, paypal_id='PP-STALE', minutes=120):
        cs = self.item()
        res = self.pending(cs)
        OrderInfo.objects.filter(pk=res.data['order_id']).update(
            paypal_order_id=paypal_id,
            created_at=timezone.now() - datetime.timedelta(minutes=minutes))
        return cs, OrderInfo.objects.get(pk=res.data['order_id'])

    def _run(self, *args):
        out = StringIO()
        call_command('cancel_stale_pending_orders', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        _cs, order = self._stale(paypal_id='')     # never started paying
        out = self._run()
        self.assertIn('WOULD-CANCEL', out)
        self.assertIn('DRY RUN', out)
        order.refresh_from_db()
        self.assertEqual(order.order_status, 'PROCESSING')

    def test_apply_cancels_only_orders_that_never_started_paying(self):
        cs = self.item()
        cs2 = self.item()
        order = OrderInfo.objects.get(pk=self.pending(cs).data['order_id'])
        attached = OrderInfo.objects.get(pk=self.pending(cs2).data['order_id'])
        OrderInfo.objects.filter(pk=attached.pk).update(paypal_order_id='PP-ATT')
        OrderInfo.objects.filter(pk__in=[order.pk, attached.pk]).update(
            created_at=timezone.now() - datetime.timedelta(minutes=120))
        with mock.patch(FETCH) as fetch:
            out = self._run('--apply')
        fetch.assert_not_called()          # policy is local: PayPal is never asked
        self.assertIn('CANCELED', out)
        self.assertIn('KEPT-ATTACHED', out)
        order.refresh_from_db()
        attached.refresh_from_db()
        cs.refresh_from_db()
        self.assertEqual((order.order_status, order.payment_status), ('CANCELED', 'UNPAID'))
        self.assertIsNone(cs.order_id)       # the pair is back in the cart
        self.assertEqual(attached.order_status, 'PROCESSING')

    def test_captured_or_approved_orders_are_kept(self):
        for status in ('COMPLETED', 'APPROVED'):
            _cs, order = self._stale(paypal_id='PP-' + status)
            with mock.patch(FETCH, return_value=paypal_order(order.total_amount, status=status)):
                out = self._run('--apply')
            order.refresh_from_db()
            self.assertEqual(order.order_status, 'PROCESSING', status)
            self.assertIn('KEPT', out)
            OrderInfo.objects.filter(pk=order.pk).update(order_status='CANCELED')

    def test_paypal_unreachable_fails_closed(self):
        _cs, order = self._stale()
        with mock.patch(FETCH, return_value=None):
            out = self._run('--apply')
        order.refresh_from_db()
        self.assertEqual(order.order_status, 'PROCESSING')
        self.assertIn('KEPT', out)

    def test_fresh_orders_and_review_orders_are_left_alone(self):
        _cs, fresh = self._stale(minutes=5)
        _cs2, review = self._stale(paypal_id='PP-REV')
        OrderInfo.objects.filter(pk=review.pk).update(needs_review=True)
        with mock.patch(FETCH, return_value={'status': 'CREATED'}):
            self._run('--apply')
        for o in (fresh, review):
            o.refresh_from_db()
            self.assertEqual(o.order_status, 'PROCESSING')

    def test_legacy_orders_without_a_paypal_id_are_never_cancelled_even_with_the_flag(self):
        cs, order = self._stale(paypal_id='')
        OrderInfo.objects.filter(pk=order.pk).update(paypal_checkout_version=None)
        with mock.patch(FETCH) as fetch:
            out = self._run('--apply')
            self.assertIn('KEPT-LEGACY', out)
            self._run('--apply', '--include-unverified')
            fetch.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.order_status, 'PROCESSING')

    def test_default_cutoff_is_30_minutes(self):
        _cs, old = self._stale(paypal_id='', minutes=31)
        _cs2, young = self._stale(paypal_id='', minutes=29)
        out = self._run('--apply')
        old.refresh_from_db()
        young.refresh_from_db()
        self.assertEqual(old.order_status, 'CANCELED')
        self.assertEqual(young.order_status, 'PROCESSING')
        from Order.management.commands.cancel_stale_pending_orders import Command
        from django.core.management.base import CommandParser
        parser = Command().create_parser('manage.py', 'cancel_stale_pending_orders')
        self.assertEqual(parser.parse_args([]).minutes, 30)

    def test_minimum_age_is_enforced(self):
        _cs, order = self._stale(minutes=10)
        with mock.patch(FETCH, return_value={'status': 'CREATED'}):
            self._run('--apply', '--minutes', '1')
        order.refresh_from_db()
        self.assertEqual(order.order_status, 'PROCESSING')


class AdminOrderListTests(_Throttled):
    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model
        self.admin = get_user_model().objects.create_superuser(
            username='root@example.com', password=TEST_PASSWORD)
        self.web = APIClient()
        self.web.force_login(self.admin)

    def _list(self, **params):
        return self.web.get('/admin/Order/orderinfo/', params, HTTP_X_FORWARDED_PROTO='https')

    def test_unpaid_hidden_by_default_but_findable(self):
        _cs, paid = self.paid_order()
        cs2 = self.item('55.00')
        res = self.pending(cs2)
        unpaid = OrderInfo.objects.get(pk=res.data['order_id'])
        page = self._list()
        self.assertEqual(page.status_code, 200)
        body = page.content.decode()
        self.assertIn(paid.order_number, body)
        self.assertNotIn(unpaid.order_number, body)
        self.assertIn(unpaid.order_number, self._list(payment_status__exact='UNPAID').content.decode())
        self.assertIn(unpaid.order_number, self._list(q=unpaid.order_number).content.decode())

    def test_single_order_page_still_opens_for_an_unpaid_order(self):
        cs = self.item()
        res = self.pending(cs)
        page = self.web.get('/admin/Order/orderinfo/%d/change/' % res.data['order_id'],
                            HTTP_X_FORWARDED_PROTO='https')
        self.assertEqual(page.status_code, 200)
