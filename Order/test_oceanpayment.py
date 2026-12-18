"""Oceanpayment embedded card (Order/oceanpayment/). FAKE credentials only: nothing in this
file is a real secret, and nothing here talks to Oceanpayment (the query client is mocked)."""
import datetime
import hashlib
import io
import logging
import uuid
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.core.checks import Error
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from Order import payments
from Order.checks import oceanpayment_checks
from Order.models import (
    OceanPaymentAttempt as Attempt, OceanPaymentEvent, OrderInfo, OrderPayment)
from Order.oceanpayment import client, config, service, signatures
from Order.oceanpayment.xml_parser import XmlRejected, parse_flat_xml
from Order.paypal_testkit import FETCH, CheckoutBase, pp_order

SECRET = 'FAKE-SECURE-CODE-unit-test'
FAKE = dict(
    OCEANPAYMENT_ENABLED=True, OCEANPAYMENT_ENV='sandbox', OCEANPAYMENT_ACCOUNT='100001',
    OCEANPAYMENT_TERMINAL_CARD='10000101', OCEANPAYMENT_SECURE_CODE_CARD=SECRET,
    OCEANPAYMENT_PUBLIC_KEY='fake-public-key',
    OCEANPAYMENT_NOTICE_URL='https://api.example.test/api/order/oceanpayment/notice',
    OCEANPAYMENT_BACK_URL='https://shop.example.test/checkout',
    OCEANPAYMENT_RESULT_URL='https://shop.example.test/payment/oceanpayment/result',
    OCEANPAYMENT_ATTEMPT_TTL_HOURS=3,
    ADMINS=[('t', 'staff@example.test')],
)
API = '/api/order/oceanpayment/'


def sha(*parts):
    return hashlib.sha256(''.join(parts).encode()).hexdigest()


# ── signatures ────────────────────────────────────────────────────────────────

class SignatureTests(SimpleTestCase):
    REQ = dict(account='100001', terminal='10000101', order_number='ELW1234-AB12CD',
               order_currency='USD', order_amount='129.95', billing_firstName='Jane',
               billing_lastName='Doe', billing_email='jane@example.com')
    RES = dict(account='100001', terminal='10000101', order_number='ELW1234-AB12CD',
               order_currency='USD', order_amount='129.95', order_notes='',
               card_number='411111***1111', payment_id='250902111334242179639',
               payment_authType='0', payment_status='1',
               payment_details='80000:Transaction Approved', payment_risk='')

    def test_golden_request_vector(self):
        self.assertEqual(
            signatures.sign_request(self.REQ, SECRET),
            'ce12570bf0061c27389bb95dfd80615fb796f8ddf5ea79c911b94914c16a20ac')

    def test_golden_result_vector_with_empty_fields(self):
        sig = '982762cc174bb1a0d7773744bb5668e7845c0e7eea7018430c25aa8e8fab68e0'
        self.assertEqual(signatures.sign(signatures.RESULT_FIELDS, self.RES, SECRET), sig)
        self.assertTrue(signatures.verify_result(dict(self.RES, signValue=sig), SECRET))
        # empty fields contribute the empty string (vendor samples concatenate every field)
        self.assertEqual(sha(*(self.RES[k] for k in signatures.RESULT_FIELDS), SECRET), sig)

    def test_golden_query_vector(self):
        self.assertEqual(
            signatures.sign_query({'account': '100001', 'terminal': '10000101',
                                   'order_number': 'ELWPROBE-1'}, SECRET),
            '99c15328937cc2961cb57325d7b598d8a273239cd274d5d9bd5bc85770f567cf')

    def test_normalize_trims_and_replaces_each_special_char_with_one_space(self):
        self.assertEqual(signatures.normalize("  O'Brien \t\n"), 'O Brien')
        self.assertEqual(signatures.normalize('a<b>c"d\'e'), 'a b c d e')
        self.assertEqual(signatures.normalize('<>'), '  ')        # trim happens BEFORE replace
        self.assertEqual(signatures.normalize('x<'), 'x ')        # ...so the new space stays
        self.assertEqual(signatures.normalize(None), '')
        self.assertEqual(signatures.normalize('José 王'), 'José 王')   # unicode untouched

    def test_apostrophe_name_is_signed_in_its_normalised_form(self):
        raw = dict(self.REQ, billing_firstName="Seán O'Brien")
        sent = signatures.normalize_fields(raw)
        self.assertEqual(sent['billing_firstName'], 'Seán O Brien')
        self.assertEqual(signatures.sign_request(sent, SECRET),
                         '9ee40b4a123a82c76326eb488506e868a55c905671b1ea13960cd87fa22fba6e')
        # signing the raw value gives the same result: sign() normalises its inputs too
        self.assertEqual(signatures.sign_request(raw, SECRET),
                         signatures.sign_request(sent, SECRET))

    def test_verify_is_case_insensitive_and_strict_about_format(self):
        good = signatures.sign(signatures.RESULT_FIELDS, self.RES, SECRET)
        self.assertTrue(signatures.signatures_equal(good, good.upper()))
        self.assertFalse(signatures.signatures_equal(good, good[:-1]))
        self.assertFalse(signatures.signatures_equal(good, good + '0'))
        self.assertFalse(signatures.signatures_equal(good, 'z' * 64))
        self.assertFalse(signatures.signatures_equal(good, ''))
        self.assertFalse(signatures.signatures_equal(good, None))
        self.assertTrue(signatures.verify_result(dict(self.RES, signValue=good.upper()), SECRET))

    def test_any_changed_signed_field_or_secret_fails(self):
        good = signatures.sign(signatures.RESULT_FIELDS, self.RES, SECRET)
        for field, value in (('order_amount', '1.00'), ('payment_status', '0'),
                             ('payment_id', '1'), ('terminal', '10000102'),
                             ('order_currency', 'EUR')):
            self.assertFalse(signatures.verify_result(
                dict(self.RES, signValue=good, **{field: value}), SECRET), field)
        self.assertFalse(signatures.verify_result(dict(self.RES, signValue=good), 'other'))
        self.assertFalse(signatures.verify_result(dict(self.RES, signValue=good), ''))

    def test_raw_values_that_vendor_signed_unnormalised_still_verify(self):
        res = dict(self.RES, payment_details="80000:Don't panic")
        raw_sig = sha(*(res[k] for k in signatures.RESULT_FIELDS), SECRET)
        self.assertTrue(signatures.verify_result(dict(res, signValue=raw_sig), SECRET))
        norm_sig = signatures.sign(signatures.RESULT_FIELDS, res, SECRET)
        self.assertTrue(signatures.verify_result(dict(res, signValue=norm_sig), SECRET))


# ── XML ───────────────────────────────────────────────────────────────────────

class XmlTests(SimpleTestCase):
    def test_flat_document_parses_and_expands_only_predefined_entities(self):
        root, f = parse_flat_xml(
            '<response><a>1</a><b>x &amp; y &lt;z&gt;</b><c/><d> sp </d></response>')
        self.assertEqual(root, 'response')
        self.assertEqual(f, {'a': '1', 'b': 'x & y <z>', 'c': '', 'd': ' sp '})

    def test_rejects_doctype_entities_and_xxe(self):
        for body in (
            '<!DOCTYPE r [<!ENTITY x "y">]><response><a>&x;</a></response>',
            '<!DOCTYPE r SYSTEM "http://127.0.0.1/evil.dtd"><response><a>1</a></response>',
            '<!DOCTYPE r [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<response><a>&xxe;</a></response>',
            '<!DOCTYPE l [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
            '<response><x>&b;</x></response>',
        ):
            with self.assertRaises(XmlRejected, msg=body[:40]):
                parse_flat_xml(body)

    def test_rejects_undefined_entity_oversize_duplicates_nesting_and_bad_input(self):
        for body in (
            '<response><a>&nope;</a></response>',
            '<response><a>1</a><a>2</a></response>',
            '<response><a><b>1</b></a></response>',
            '<response><a>1</a>', '', '   ', 'not xml', b'\xff\xfe<response/>',
            '<response>' + '<f>%s</f>' % ('x' * 5000) + '</response>',
        ):
            with self.assertRaises(XmlRejected, msg=str(body)[:40]):
                parse_flat_xml(body)
        with self.assertRaises(XmlRejected):
            parse_flat_xml('<response>' + 'x' * 70000 + '</response>')
        with self.assertRaises(XmlRejected):
            parse_flat_xml('<other><a>1</a></other>', root='response')

    def test_query_reply_container_and_nested_token_block(self):
        body = ('<response><paymentInfo><a>1</a><networkToken><create_status>3</create_status>'
                '</networkToken><z>9</z></paymentInfo></response>')
        _root, f = parse_flat_xml(body, container='paymentInfo', allow_nested=True)
        self.assertEqual((f['a'], f['z']), ('1', '9'))
        self.assertNotIn('create_status', f)
        with self.assertRaises(XmlRejected):
            parse_flat_xml(body, container='paymentInfo')            # nested not allowed
        with self.assertRaises(XmlRejected):
            parse_flat_xml('<response><x><a>1</a></x></response>', container='paymentInfo')


# ── shared fixtures ───────────────────────────────────────────────────────────

@override_settings(**FAKE)
class OceanBase(CheckoutBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        mail.outbox = []

    def prepare(self, order_id, key=None, client=None, **extra):
        key = key or uuid.uuid4().hex
        res = (client or self.client).post(
            API + 'embedded/prepare', {'order_id': order_id, 'idempotency_key': key, **extra},
            format='json')
        return key, res

    def prepared(self, **kw):
        data = self.pending(**kw)
        key, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 200, res.content)
        return data, Attempt.objects.get(pk=res.data['attempt_id']), res

    def fields(self, attempt, **over):
        f = dict(
            notice_type='transaction', push_dateTime='2026-12-18 10:00:00', response_type='1',
            account='100001', terminal=attempt.terminal, methods='Credit Card',
            order_number=attempt.merchant_ref, card_country='US', order_currency='USD',
            order_amount='%.2f' % attempt.expected_amount, order_notes='',
            card_number='411111***1111', card_type='Visa', payment_country='US',
            payment_id='PAY%s' % uuid.uuid4().hex[:12], payment_authType='0', payment_status='1',
            payment_details='80000:Transaction Approved', payment_solutions='',
            payment_risk='', payment_amount='%.2f' % attempt.expected_amount)
        f.update(over)
        f['signValue'] = signatures.sign(signatures.RESULT_FIELDS, f, SECRET).upper()
        return f

    @staticmethod
    def xml(fields):
        from xml.sax.saxutils import escape
        return '<response>%s</response>' % ''.join(
            '<%s>%s</%s>' % (k, escape(v), k) for k, v in fields.items())

    def notice(self, fields=None, body=None, client=None):
        body = body if body is not None else self.xml(fields)
        with self.captureOnCommitCallbacks(execute=True):     # staff alerts go out on commit
            return (client or self.client).post(API + 'notice', data=body,
                                                content_type='application/xml')

    def send_notice(self, attempt, **over):
        return self.notice(self.fields(attempt, **over))

    def reload(self, attempt):
        attempt.refresh_from_db()
        return attempt


# ── prepare ───────────────────────────────────────────────────────────────────

class PrepareTests(OceanBase):
    def test_returns_signed_params_for_server_computed_amount_and_never_the_secret(self):
        data, attempt, res = self.prepared()
        params = res.data['params']
        self.assertEqual(res.data['amount'], '%.2f' % Decimal(str(data['total_amount'])))
        self.assertEqual(params['order_amount'], res.data['amount'])
        self.assertEqual(params['order_currency'], 'USD')
        self.assertEqual(params['order_number'], attempt.merchant_ref)
        self.assertTrue(attempt.merchant_ref.startswith(data['order_number'] + '-'))
        self.assertEqual(params['terminal'], '10000101')
        self.assertEqual(params['key'], 'fake-public-key')
        self.assertEqual(params['backUrl'], FAKE['OCEANPAYMENT_BACK_URL'])
        self.assertEqual(params['noticeUrl'], FAKE['OCEANPAYMENT_NOTICE_URL'])
        self.assertEqual(params['methods'], 'Credit Card')
        expected = sha(params['account'], params['terminal'], params['order_number'],
                       params['order_currency'], params['order_amount'],
                       params['billing_firstName'], params['billing_lastName'],
                       params['billing_email'], SECRET)
        self.assertEqual(params['signValue'], expected)
        self.assertNotIn(SECRET, res.content.decode())
        self.assertNotIn('secure', ' '.join(params).lower())
        self.assertEqual(res.data['environment'], 'sandbox')
        self.assertEqual(Attempt.objects.get().state, Attempt.READY)

    def test_attempt_is_persisted_before_params_are_returned(self):
        data = self.pending()
        seen = {}
        real = service._prepare_body

        def spy(attempt):
            seen['persisted'] = Attempt.objects.filter(pk=attempt.pk).exists()
            seen['in_txn'] = transaction.get_connection().in_atomic_block
            return real(attempt)
        with mock.patch.object(service, '_prepare_body', spy):
            _key, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 200)
        self.assertTrue(seen['persisted'])

    def test_client_cannot_change_the_amount(self):
        data = self.pending()
        _key, res = self.prepare(data['order_id'], amount='0.01', order_amount='0.01',
                                 total_amount='0.01', currency='EUR')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['amount'], '%.2f' % Decimal(str(data['total_amount'])))
        self.assertEqual(res.data['currency'], 'USD')

    def test_same_key_replays_byte_identical_params(self):
        data = self.pending()
        key, first = self.prepare(data['order_id'])
        _k, second = self.prepare(data['order_id'], key=key)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.content, second.content)
        self.assertEqual(Attempt.objects.count(), 1)

    def test_other_key_while_one_attempt_is_live_reuses_it(self):
        data = self.pending()
        _k, first = self.prepare(data['order_id'])
        _k, second = self.prepare(data['order_id'])
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.data['attempt_id'], second.data['attempt_id'])
        self.assertEqual(Attempt.objects.count(), 1)

    def test_pending_attempt_answers_payment_in_progress(self):
        data, attempt, _ = self.prepared()
        Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.PENDING)
        _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'payment_in_progress')

    def test_retry_after_definitive_failure_gets_a_fresh_reference(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_status='0')
        self.assertEqual(self.reload(attempt).state, Attempt.FAILED)
        _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 200)
        self.assertNotEqual(res.data['params']['order_number'], attempt.merchant_ref)
        self.assertEqual(Attempt.objects.count(), 2)

    def test_old_key_after_failure_is_refused(self):
        data = self.pending()
        key, res = self.prepare(data['order_id'])
        attempt = Attempt.objects.get()
        self.send_notice(attempt, payment_status='0')
        _k, again = self.prepare(data['order_id'], key=key)
        self.assertEqual((again.status_code, again.data['code']), (409, 'attempt_closed'))

    def test_partial_unique_constraint_allows_one_live_attempt_only(self):
        data, attempt, _ = self.prepared()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Attempt.objects.create(
                order=attempt.order, terminal='x', merchant_ref='DUP-1', state=Attempt.READY,
                expected_amount=Decimal('1.00'), idempotency_key='other-key-1234')
        Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.FAILED)
        Attempt.objects.create(
            order=attempt.order, terminal='x', merchant_ref='DUP-2', state=Attempt.READY,
            expected_amount=Decimal('1.00'), idempotency_key='other-key-5678')

    def test_flag_off_fails_closed_and_changes_nothing(self):
        data = self.pending()
        with override_settings(OCEANPAYMENT_ENABLED=False):
            _k, res = self.prepare(data['order_id'])
            self.assertEqual(res.status_code, 503)
            self.assertEqual(res.data['code'], 'oceanpayment_disabled')
        self.assertEqual(Attempt.objects.count(), 0)
        self.assertEqual(self.order(data['order_id']).order_status, 'PROCESSING')

    def test_incomplete_configuration_fails_closed(self):
        data = self.pending()
        with override_settings(OCEANPAYMENT_SECURE_CODE_CARD=''):
            _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 503)

    def test_validation(self):
        data = self.pending()
        for body in ({'order_id': data['order_id']},
                     {'order_id': data['order_id'], 'idempotency_key': 'short'},
                     {'order_id': 'abc', 'idempotency_key': uuid.uuid4().hex},
                     {'idempotency_key': uuid.uuid4().hex}):
            res = self.client.post(API + 'embedded/prepare', body, format='json')
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.data['code'], 'invalid_request')
        self.assertEqual(Attempt.objects.count(), 0)

    def test_billing_defaults_to_shipping_and_is_normalised(self):
        data, attempt, res = self.prepared()
        p = res.data['params']
        self.assertTrue(p['billing_firstName'] and p['billing_lastName'])
        self.assertEqual(p['billing_email'], self.order(data['order_id']).email or p['billing_email'])
        self.assertEqual(p['billing_country'], 'US')
        self.assertTrue(p['productName'] and p['productSku'] and p['productNum'] and p['productPrice'])

    def test_client_billing_with_apostrophe_is_signed_as_sent(self):
        data = self.pending()
        _k, res = self.prepare(data['order_id'], billing={
            'first_name': "Seán", 'last_name': "O'Brien <b>", 'email': 'a@example.com',
            'country': 'us', 'state': 'NY', 'city': 'New York', 'address': '1 Main "St"',
            'zip': '10001', 'phone': '+1 212 555 0100'})
        self.assertEqual(res.status_code, 200, res.content)
        p = res.data['params']
        self.assertEqual(p['billing_firstName'], 'Seán')
        self.assertEqual(p['billing_lastName'], 'O Brien  b')   # trimmed, each special char -> ' '
        for k in ('billing_lastName', 'billing_address'):
            self.assertFalse(set(p[k]) & set('<>\'"'), k)
        self.assertEqual(p['billing_country'], 'US')
        self.assertEqual(p['signValue'], sha(
            p['account'], p['terminal'], p['order_number'], p['order_currency'],
            p['order_amount'], p['billing_firstName'], p['billing_lastName'],
            p['billing_email'], SECRET))

    def test_mononym_without_billing_name_is_refused_not_invented(self):
        data = self.pending()
        from General.models import Address
        Address.objects.filter(pk=self.address.pk).update(full_name='Cher')
        order = self.order(data['order_id'])
        order.address.full_name = 'Cher'
        order.address.save()
        _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 400)
        self.assertIn('last_name', res.data['fields'])
        _k, ok = self.prepare(data['order_id'], billing={'last_name': 'Sarkisian', 'first_name': 'Cher'})
        self.assertEqual(ok.status_code, 200, ok.content)

    # -- ownership ----------------------------------------------------------
    def test_other_member_gets_404(self):
        data = self.pending()
        other = self.guest_client()
        from django.contrib.auth import get_user_model
        u = get_user_model().objects.create_user(username='o@example.com', password='x-pass-123')
        other.force_login(u)
        _k, res = self.prepare(data['order_id'], client=other)
        self.assertEqual(res.status_code, 404)
        _k, res = self.prepare(data['order_id'], client=self.guest_client())
        self.assertEqual(res.status_code, 404)
        self.assertEqual(Attempt.objects.count(), 0)

    def test_guest_owns_only_its_session_order(self):
        guest = self.guest_client()
        data = self.guest_pending(guest)
        _k, res = self.prepare(data['order_id'], client=guest)
        self.assertEqual(res.status_code, 200, res.content)
        _k, res = self.prepare(data['order_id'], client=self.guest_client())
        self.assertEqual(res.status_code, 404)
        _k, res = self.prepare(data['order_id'])          # a signed-in stranger
        self.assertEqual(res.status_code, 404)

    # -- state refusals -----------------------------------------------------
    def test_paid_cancelled_review_recorded_and_legacy_orders_are_refused(self):
        for fields in ({'payment_status': 'PAID'}, {'order_status': 'CANCELED'},
                       {'needs_review': True}):
            data = self.pending()
            OrderInfo.objects.filter(pk=data['order_id']).update(**fields)
            _k, res = self.prepare(data['order_id'])
            self.assertEqual((res.status_code, res.data['code']), (409, 'order_not_payable'), fields)
        data = self.pending()
        OrderPayment.objects.create(transaction_id='T-X1', order=self.order(data['order_id']))
        _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 409)
        data = self.pending(version=None)
        _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(Attempt.objects.count(), 0)

    def test_checkout_changed_since_prepare_refuses_replay(self):
        data, attempt, _ = self.prepared()
        OrderInfo.objects.filter(pk=data['order_id']).update(total_amount=Decimal('1.00'))
        _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 409)


class ExclusionTests(OceanBase):
    """PayPal <-> Oceanpayment mutual exclusion and cancel protection."""

    def test_paypal_attempt_blocks_prepare(self):
        data = self.pending()
        _a, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 200)
        _k, res = self.prepare(data['order_id'])
        self.assertEqual((res.status_code, res.data['code']), (409, 'payment_in_progress'))
        self.assertEqual(Attempt.objects.count(), 0)

    def test_paypal_order_id_blocks_prepare(self):
        data = self.pending()
        OrderInfo.objects.filter(pk=data['order_id']).update(paypal_order_id='PP-ABCDE')
        _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 409)

    def test_live_ocean_attempt_blocks_paypal_begin_and_attach(self):
        data, attempt, _ = self.prepared()
        _a, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'order_not_payable')
        self.assertEqual(res.data['payment_state'], 'unresolved')
        res = self.attach(data['order_id'], str(uuid.uuid4()),
                          paypal=pp_order(data['total_amount'], data['order_number']))
        self.assertEqual(res.status_code, 409)
        self.assertIsNone(self.order(data['order_id']).paypal_attempt_id)

    def test_guest_paypal_begin_blocked_too(self):
        guest = self.guest_client()
        data = self.guest_pending(guest)
        self.prepare(data['order_id'], client=guest)
        _a, res = self.begin(data['order_id'], client=guest, path='begin_paypal_attempt_guest')
        self.assertEqual(res.status_code, 409)

    def test_paypal_status_reports_unresolved_while_card_attempt_is_live(self):
        data, attempt, _ = self.prepared()
        res = self.client.get('/api/order/paypal_attempt_status', {'order_id': data['order_id']})
        self.assertEqual(res.data['state'], 'unresolved')
        self.assertFalse(res.data['can_retry_payment'])

    def test_every_cancel_path_refuses_a_live_card_attempt(self):
        for state in Attempt.LIVE_STATES:
            data, attempt, _ = self.prepared()
            Attempt.objects.filter(pk=attempt.pk).update(state=state)
            self.assertEqual(payments.cancellation_block_reason(self.order(data['order_id'])),
                             'OCEAN_ATTEMPT', state)
            res = self.client.delete('/api/order/cancel_pending/%d' % data['order_id'])
            self.assertEqual(res.status_code, 409, state)
            self.assertEqual(res.data['code'], 'payment_in_progress')
            self.assertEqual(self.order(data['order_id']).order_status, 'PROCESSING')
            Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.CLOSED)

    def test_stale_cleanup_keeps_it(self):
        data, attempt, _ = self.prepared()
        OrderInfo.objects.filter(pk=data['order_id']).update(
            created_at=timezone.now() - datetime.timedelta(hours=5))
        out = io.StringIO()
        call_command('cancel_stale_pending_orders', '--apply', stdout=out)
        self.assertIn('KEPT-OCEAN_ATTEMPT', out.getvalue())
        self.assertEqual(self.order(data['order_id']).order_status, 'PROCESSING')

    def test_closed_and_failed_attempts_release_the_order(self):
        for state in (Attempt.FAILED, Attempt.CLOSED):
            data, attempt, _ = self.prepared()
            Attempt.objects.filter(pk=attempt.pk).update(state=state)
            self.assertIsNone(payments.cancellation_block_reason(self.order(data['order_id'])))
            self.assertIsNone(payments.payable_state_problem(self.order(data['order_id']),
                                                             check_quote=False))

    def test_without_ocean_attempts_paypal_behaves_as_before(self):
        data = self.pending()
        a, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(payments.attempt_state(self.order(data['order_id'])), 'started')


# ── notice ────────────────────────────────────────────────────────────────────

class NoticeTests(OceanBase):
    def test_valid_success_marks_paid_once_and_acks_exactly(self):
        data, attempt, _ = self.prepared()
        with mock.patch.object(payments, 'finalize_paid_order') as fin:
            res = self.send_notice(attempt, payment_id='PAY-1')
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.content, b'receive-ok')
            self.assertEqual(res['Content-Type'], 'text/plain')
            order = self.order(data['order_id'])
            self.assertEqual((order.payment_status, order.payment_type), ('PAID', 'ocean_card'))
            self.assertFalse(order.needs_review)
            pay = OrderPayment.objects.get()
            self.assertEqual((pay.transaction_id, pay.payment_gateway, pay.payment_method,
                              pay.gateway_transaction_id, pay.transaction_status),
                             ('PAY-1', 'ocean_payment', 'credit_card', attempt.merchant_ref,
                              'completed'))
            self.assertEqual(self.reload(attempt).state, Attempt.SUCCEEDED)
            # a redelivery of the very same message changes nothing and finalises nothing twice
            same = self.fields(attempt, payment_id='PAY-1')
            for _ in range(2):
                self.assertEqual(self.notice(same).content, b'receive-ok')
            self.assertEqual(OrderPayment.objects.count(), 1)
            self.assertEqual(fin.call_count, 1)
        status = self.client.get(API + 'status/%s' % attempt.id)
        self.assertEqual(status.data['outcome'], 'paid')
        self.assertEqual(status.data['order_number'], data['order_number'])

    def test_authtype_2_three_d_sale_settles(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_authType='2')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_forged_signature_is_ignored_but_acked(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt)
        f['signValue'] = '0' * 64
        res = self.notice(f)
        self.assertEqual(res.content, b'receive-ok')
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        self.assertEqual(OrderPayment.objects.count(), 0)
        self.assertEqual(self.reload(attempt).state, Attempt.READY)
        self.assertEqual(OceanPaymentEvent.objects.count(), 0)

    def test_tampered_amount_after_signing_is_a_forgery(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt)
        f['order_amount'] = '0.01'
        self.assertEqual(self.notice(f).content, b'receive-ok')
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')

    def test_signed_but_wrong_amount_currency_terminal_account_goes_to_review(self):
        for over in ({'order_amount': '1.00', 'payment_amount': '1.00'},
                     {'order_currency': 'EUR'}, {'terminal': '99999999'},
                     {'account': '555555'}):
            mail.outbox = []
            cache.clear()
            data, attempt, _ = self.prepared()
            res = self.send_notice(attempt, **over)
            self.assertEqual(res.content, b'receive-ok')
            order = self.order(data['order_id'])
            self.assertEqual((order.payment_status, order.needs_review),
                             ('PROCESSING', True), over)
            self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1, over)
            self.assertEqual(self.reload(attempt).state, Attempt.REVIEW)
            self.assertTrue(mail.outbox, over)
            self.assertIsNotNone(payments.cancellation_block_reason(order), over)

    def test_payment_amount_must_equal_order_amount(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_amount='1.00')
        order = self.order(data['order_id'])
        self.assertTrue(order.needs_review)
        self.assertNotEqual(order.payment_status, 'PAID')
        data2, attempt2, _ = self.prepared()
        self.send_notice(attempt2, payment_amount='')
        self.assertTrue(self.order(data2['order_id']).needs_review)

    def test_preauth_and_unknown_auth_types_are_quarantined(self):
        for auth in ('1', '3', '9', ''):
            data, attempt, _ = self.prepared()
            self.send_notice(attempt, payment_authType=auth)
            order = self.order(data['order_id'])
            self.assertEqual((order.payment_status, order.needs_review), ('PROCESSING', True), auth)
            self.assertEqual(self.reload(attempt).state, Attempt.REVIEW)

    def test_pending_preauth_notice_alerts_staff_without_money_record(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_status='-1', payment_authType='1')
        self.assertEqual(self.reload(attempt).state, Attempt.REVIEW)
        self.assertEqual(OrderPayment.objects.count(), 0)
        self.assertTrue(mail.outbox)

    def test_non_transaction_notices_are_recorded_alerted_and_never_settle(self):
        data, attempt, _ = self.prepared()
        for kind in ('refund', 'dispute', 'chargeback', 'high-risk', 'fraud', 'customs'):
            mail.outbox = []
            f = dict(notice_type=kind, order_number=attempt.merchant_ref, payment_status='1',
                     payment_id='PAY-R-%s' % kind, order_amount='%.2f' % attempt.expected_amount,
                     signValue='0' * 64)
            res = self.notice(f)
            self.assertEqual(res.content, b'receive-ok', kind)
            self.assertEqual(len(mail.outbox), 1, kind)
        self.assertEqual(OceanPaymentEvent.objects.filter(
            outcome='non_transaction_notice').count(), 6)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        self.assertEqual(OrderPayment.objects.count(), 0)
        self.assertEqual(self.reload(attempt).state, Attempt.READY)
        # a redelivery does not mail again; an unknown reference is dropped silently
        mail.outbox = []
        self.notice(dict(notice_type='refund', order_number=attempt.merchant_ref,
                         payment_status='1', payment_id='PAY-R-refund',
                         order_amount='%.2f' % attempt.expected_amount, signValue='0' * 64))
        self.notice(dict(notice_type='refund', order_number='NOPE-1', signValue='x'))
        self.assertEqual(mail.outbox, [])

    def test_fail_then_success_settles_and_success_is_never_downgraded(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_status='0', payment_id='PAY-F')
        self.assertEqual(self.reload(attempt).state, Attempt.FAILED)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        self.send_notice(attempt, payment_status='1', payment_id='PAY-F')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
        self.assertEqual(self.reload(attempt).state, Attempt.SUCCEEDED)
        self.send_notice(attempt, payment_status='0', payment_id='PAY-F')
        self.send_notice(attempt, payment_status='-1', payment_id='PAY-F')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
        self.assertEqual(self.reload(attempt).state, Attempt.SUCCEEDED)

    def test_pending_moves_to_pending_and_is_not_revived_after_failure(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_status='-1', payment_authType='2', payment_id='PAY-P')
        self.assertEqual(self.reload(attempt).state, Attempt.PENDING)
        self.assertEqual(self.client.get(API + 'status/%s' % attempt.id).data['outcome'],
                         'processing')
        self.send_notice(attempt, payment_status='0', payment_id='PAY-P')
        self.assertEqual(self.reload(attempt).state, Attempt.FAILED)
        self.send_notice(attempt, payment_status='-1', payment_authType='2', payment_id='PAY-P')
        self.assertEqual(self.reload(attempt).state, Attempt.FAILED)

    def test_second_distinct_successful_payment_goes_to_review(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_id='PAY-A')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
        mail.outbox = []
        self.send_notice(attempt, payment_id='PAY-B')
        order = self.order(data['order_id'])
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)
        self.assertTrue(order.needs_review)
        self.assertEqual(order.payment_status, 'PAID')       # the first payment stays valid
        self.assertEqual(self.reload(attempt).state, Attempt.REVIEW)
        self.assertTrue(mail.outbox)
        self.send_notice(attempt, payment_id='PAY-B')         # redelivery: no third row
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)

    def test_success_on_failed_attempt_after_a_new_attempt_paid_is_a_duplicate(self):
        data, a1, _ = self.prepared()
        self.send_notice(a1, payment_status='0', payment_id='PAY-1')
        _k, res = self.prepare(data['order_id'])
        a2 = Attempt.objects.get(pk=res.data['attempt_id'])
        self.send_notice(a2, payment_id='PAY-2')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
        self.send_notice(a1, payment_id='PAY-1')              # the first card finally went through
        order = self.order(data['order_id'])
        self.assertTrue(order.needs_review)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)

    def test_success_for_a_cancelled_order_is_recorded_and_reviewed_not_dropped(self):
        data, attempt, _ = self.prepared()
        Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.CLOSED)
        OrderInfo.objects.filter(pk=data['order_id']).update(order_status='CANCELED')
        self.send_notice(attempt, payment_id='PAY-LATE')
        order = self.order(data['order_id'])
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)
        self.assertTrue(order.needs_review)
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertEqual(self.reload(attempt).state, Attempt.REVIEW)
        self.assertTrue(mail.outbox)

    def test_total_changed_after_prepare_is_reviewed(self):
        data, attempt, _ = self.prepared()
        with mock.patch.object(payments, 'settlement_problems', return_value=['total changed']):
            self.send_notice(attempt)
        order = self.order(data['order_id'])
        self.assertTrue(order.needs_review)
        self.assertEqual(OrderPayment.objects.count(), 1)

    def test_same_payment_id_cannot_settle_two_orders(self):
        _d1, a1, _ = self.prepared()
        self.send_notice(a1, payment_id='PAY-SAME')
        d2, a2, _ = self.prepared()
        self.send_notice(a2, payment_id='PAY-SAME')
        self.assertEqual(OrderPayment.objects.filter(transaction_id='PAY-SAME').count(), 1)
        self.assertNotEqual(self.order(d2['order_id']).payment_status, 'PAID')
        self.assertEqual(self.reload(a2).state, Attempt.REVIEW)

    def test_unknown_reference_with_valid_signature_alerts_staff_marks_nothing(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, order_number='ELW-UNKNOWN-1')
        self.assertEqual(self.notice(f).content, b'receive-ok')
        self.assertEqual(OrderPayment.objects.count(), 0)
        self.assertTrue(mail.outbox)
        self.assertTrue(OceanPaymentEvent.objects.filter(outcome='unknown_reference').exists())

    def test_garbage_and_hostile_bodies_are_acked_and_harmless(self):
        data, attempt, _ = self.prepared()
        for body in ('', 'nope', '<response><a>1</a><a>2</a></response>',
                     '<!DOCTYPE r [<!ENTITY x "y">]><response><a>&x;</a></response>',
                     '<response>' + 'x' * 70000 + '</response>'):
            self.assertEqual(self.notice(body=body).content, b'receive-ok')
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')

    def test_database_trouble_answers_500_so_oceanpayment_retries(self):
        data, attempt, _ = self.prepared()
        with mock.patch.object(service, 'handle_notice', side_effect=DatabaseError('down')):
            res = self.send_notice(attempt)
        self.assertEqual(res.status_code, 500)
        self.assertNotEqual(res.content, b'receive-ok')
        # nothing half-applied; the redelivery then works
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        self.assertEqual(self.send_notice(attempt).content, b'receive-ok')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_failure_inside_the_transaction_rolls_everything_back(self):
        data, attempt, _ = self.prepared()
        with mock.patch.object(payments, 'apply_settlement', side_effect=DatabaseError('boom')):
            res = self.send_notice(attempt)
        self.assertEqual(res.status_code, 500)
        self.assertEqual(OrderPayment.objects.count(), 0)
        self.assertEqual(self.reload(attempt).state, Attempt.READY)

    def test_flag_off_notice_is_503(self):
        data, attempt, _ = self.prepared()
        with override_settings(OCEANPAYMENT_ENABLED=False):
            res = self.send_notice(attempt)
        self.assertEqual(res.status_code, 503)
        self.assertNotEqual(res.content, b'receive-ok')
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')

    def test_get_is_not_allowed_and_no_csrf_or_login_needed(self):
        self.assertEqual(self.client.get(API + 'notice').status_code, 405)
        from rest_framework.test import APIClient
        c = APIClient(enforce_csrf_checks=True)
        data, attempt, _ = self.prepared()
        res = c.post(API + 'notice', data=self.xml(self.fields(attempt)),
                     content_type='application/xml')
        self.assertEqual(res.content, b'receive-ok')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_logs_never_contain_the_secret_signatures_or_card_data(self):
        data, attempt, _ = self.prepared()
        good = self.fields(attempt)
        forged = dict(good, signValue='a1' * 32)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        old = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            self.notice(forged)
            self.notice(good)
            self.notice(body='<!DOCTYPE x><response/>')
            with mock.patch.object(service, 'handle_notice', side_effect=DatabaseError('x')):
                self.notice(good)
            self.client.post(API + 'back', good)
        finally:
            root.removeHandler(handler)
            root.setLevel(old)
        text = stream.getvalue()
        self.assertTrue(text)               # something was logged...
        for leak in (SECRET, good['signValue'], good['signValue'].lower(), forged['signValue'],
                     '411111***1111', 'fake-public-key'):
            self.assertNotIn(leak, text)


# ── back / status / capabilities ──────────────────────────────────────────────

class BackStatusTests(OceanBase):
    def test_back_with_valid_signature_redirects_but_never_pays(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt)
        with mock.patch('Order.oceanpayment.client.query_order',
                        side_effect=client.QueryError('down')) as q:
            res = self.client.post(API + 'back', f)
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res['Location'],
                         FAKE['OCEANPAYMENT_RESULT_URL'] + '?attempt=%s' % attempt.id)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        self.assertEqual(OrderPayment.objects.count(), 0)
        self.assertEqual(self.reload(attempt).state, Attempt.READY)
        self.assertTrue(OceanPaymentEvent.objects.filter(source='back', verified=True).exists())
        q.assert_called_once()            # unconfirmed attempt: asked Oceanpayment, not the browser

    def test_back_can_only_settle_through_a_verified_status_query(self):
        data, attempt, _ = self.prepared()
        answer = self.query_answer(attempt, payment_results='1', payment_id='PAY-Q1')
        with mock.patch('Order.oceanpayment.client.query_order', return_value=answer):
            res = self.client.post(API + 'back', self.fields(attempt, payment_status='1'))
        self.assertEqual(res.status_code, 303)
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
        # the browser alone (query says not found / failed) never pays
        data2, a2, _ = self.prepared()
        answer = self.query_answer(a2, payment_results='2')
        with mock.patch('Order.oceanpayment.client.query_order', return_value=answer):
            self.client.post(API + 'back', self.fields(a2, payment_status='1'))
        self.assertEqual(self.order(data2['order_id']).payment_status, 'UNPAID')

    def query_answer(self, attempt, **over):
        f = dict(account='100001', terminal=attempt.terminal, order_number=attempt.merchant_ref,
                 order_currency='USD', order_amount='%.2f' % attempt.expected_amount,
                 payment_id='', payment_results='2', auth_status='0', payment_dateTime='')
        f.update(over)
        return f

    def test_back_with_bad_signature_or_unknown_ref_redirects_without_attempt(self):
        data, attempt, _ = self.prepared()
        bad = self.fields(attempt)
        bad['signValue'] = '0' * 64
        res = self.client.post(API + 'back', bad)
        self.assertEqual((res.status_code, res['Location']), (303, FAKE['OCEANPAYMENT_RESULT_URL']))
        res = self.client.post(API + 'back', self.fields(attempt, order_number='NOPE'))
        self.assertEqual(res['Location'], FAKE['OCEANPAYMENT_RESULT_URL'])
        res = self.client.post(API + 'back', {'order_number': attempt.merchant_ref})
        self.assertEqual(res['Location'], FAKE['OCEANPAYMENT_RESULT_URL'])
        self.assertEqual(self.client.get(API + 'back').status_code, 405)
        self.assertEqual(OceanPaymentEvent.objects.count(), 0)

    def test_back_flag_off_503(self):
        with override_settings(OCEANPAYMENT_ENABLED=False):
            self.assertEqual(self.client.post(API + 'back', {}).status_code, 503)

    def test_status_is_ownership_checked_and_minimal(self):
        data, attempt, _ = self.prepared()
        res = self.client.get(API + 'status/%s' % attempt.id)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(set(res.data), {'attempt_id', 'outcome', 'retry_allowed', 'order_id',
                                         'order_number'})
        self.assertEqual((res.data['outcome'], res.data['order_number']), ('processing', None))
        self.assertEqual(self.guest_client().get(API + 'status/%s' % attempt.id).status_code, 404)
        self.assertEqual(self.client.get(API + 'status/%s' % uuid.uuid4()).status_code, 404)
        guest = self.guest_client()
        gdata = self.guest_pending(guest)
        self.prepare(gdata['order_id'], client=guest)
        gattempt = Attempt.objects.get(order_id=gdata['order_id'])
        self.assertEqual(guest.get(API + 'status/%s' % gattempt.id).status_code, 200)
        self.assertEqual(self.client.get(API + 'status/%s' % gattempt.id).status_code, 404)

    def test_status_outcomes_and_retry_flag(self):
        data, attempt, _ = self.prepared()
        for state, outcome in ((Attempt.INITIATING, 'processing'), (Attempt.READY, 'processing'),
                               (Attempt.PENDING, 'processing'), (Attempt.UNKNOWN, 'processing'),
                               (Attempt.REVIEW, 'review'), (Attempt.FAILED, 'failed'),
                               (Attempt.CLOSED, 'failed')):
            Attempt.objects.filter(pk=attempt.pk).update(state=state)
            body = self.client.get(API + 'status/%s' % attempt.id).data
            self.assertEqual(body['outcome'], outcome, state)
            self.assertEqual(body['retry_allowed'], state in (Attempt.FAILED, Attempt.CLOSED))

    def test_status_flag_off_503(self):
        data, attempt, _ = self.prepared()
        with override_settings(OCEANPAYMENT_ENABLED=False):
            self.assertEqual(self.client.get(API + 'status/%s' % attempt.id).status_code, 503)

    def test_capabilities(self):
        res = self.guest_client().get(API + 'capabilities')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data, {'enabled': True, 'environment': 'sandbox', 'methods': ['card'],
                                    'card_brands': ['visa', 'mastercard', 'maestro', 'diners',
                                                    'discover']})
        self.assertNotIn(SECRET, res.content.decode())
        self.assertNotIn('fake-public-key', res.content.decode())
        with override_settings(OCEANPAYMENT_ENABLED=False):
            res = self.guest_client().get(API + 'capabilities')
        self.assertEqual((res.status_code, res.data['enabled'], res.data['methods']),
                         (200, False, []))


# ── query client + reconcile ──────────────────────────────────────────────────

@override_settings(**FAKE)
class ClientTests(SimpleTestCase):
    @staticmethod
    def reply(order_number='ELW-1', results='2', **over):
        f = dict(account='100001', terminal='10000101', order_number=order_number,
                 order_currency='USD', order_amount='10.00', order_sourceUrl='',
                 payment_id='P1', payment_results=results, payment_dateTime='', auth_status='0')
        f.update(over)
        sig = signatures.sign(signatures.QUERY_RESPONSE_FIELDS, f, SECRET)
        body = ('<response><paymentInfo>%s<signValue>%s</signValue>'
                '<networkToken><create_status>3</create_status></networkToken></paymentInfo>'
                '</response>' % (''.join('<%s>%s</%s>' % (k, v, k) for k, v in f.items()), sig))
        return mock.Mock(status_code=200, content=body.encode())

    def test_verified_answer_and_request_shape(self):
        post = mock.Mock(return_value=self.reply())
        fields = client.query_order('ELW-1', post=post)
        self.assertEqual(fields['payment_results'], '2')
        (url,), kw = post.call_args
        self.assertEqual(url, 'https://test-query.oceanpayment.com/service/check/normal')
        self.assertEqual(kw['data']['signValue'], sha('100001', '10000101', 'ELW-1', SECRET))
        self.assertIn('timeout', kw)
        self.assertNotIn('secure', ' '.join(kw['data']).lower())

    def test_production_host(self):
        with override_settings(OCEANPAYMENT_ENV='production'):
            self.assertEqual(config.query_url(), 'https://query.oceanpayment.com/service/check/normal')

    def test_untrusted_answers_are_errors(self):
        bad_sig = self.reply()
        bad_sig.content = bad_sig.content.replace(b'<payment_results>2', b'<payment_results>1')
        for resp in (bad_sig, self.reply(order_number='OTHER'), mock.Mock(status_code=500, content=b''),
                     mock.Mock(status_code=200, content=b'<!DOCTYPE x><response/>'),
                     self.reply(account='555555')):
            with self.assertRaises(client.QueryError):
                client.query_order('ELW-1', post=mock.Mock(return_value=resp))
        import requests
        with self.assertRaises(client.QueryError):
            client.query_order('ELW-1', post=mock.Mock(side_effect=requests.Timeout()))


class ReconcileTests(OceanBase):
    CMD = 'Order.management.commands.reconcile_oceanpayment.query_order'

    def run_cmd(self, answer, *args, **kw):
        out = io.StringIO()
        with mock.patch(self.CMD, **({'side_effect': answer} if isinstance(answer, Exception)
                                     else {'return_value': answer})):
            call_command('reconcile_oceanpayment', *args, '--min-age-minutes', '0',
                         stdout=out, stderr=io.StringIO())
        return out.getvalue()

    def answer(self, attempt, **over):
        f = dict(account='100001', terminal=attempt.terminal, order_number=attempt.merchant_ref,
                 order_currency='USD', order_amount='%.2f' % attempt.expected_amount,
                 payment_id='', payment_results='2', auth_status='0', payment_dateTime='')
        f.update(over)
        return f

    def age(self, attempt, hours):
        Attempt.objects.filter(pk=attempt.pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=hours))

    def test_dry_run_changes_nothing(self):
        data, attempt, _ = self.prepared()
        out = self.run_cmd(self.answer(attempt, payment_results='1', payment_id='P9'))
        self.assertIn('PAID-AT-GATEWAY', out)
        self.assertIn('dry run', out)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')

    def test_apply_settles_a_missed_success_like_a_notice(self):
        data, attempt, _ = self.prepared()
        with mock.patch.object(payments, 'finalize_paid_order') as fin:
            out = self.run_cmd(self.answer(attempt, payment_results='1', payment_id='P9'), '--apply')
            self.assertIn('paid', out)
            self.run_cmd(self.answer(attempt, payment_results='1', payment_id='P9'), '--apply')
        order = self.order(data['order_id'])
        self.assertEqual((order.payment_status, order.payment_type), ('PAID', 'ocean_card'))
        self.assertEqual(OrderPayment.objects.count(), 1)
        self.assertEqual(fin.call_count, 1)
        self.assertEqual(self.reload(attempt).state, Attempt.SUCCEEDED)

    def test_late_success_after_close_is_found_and_reviewed_never_dropped(self):
        data, attempt, _ = self.prepared()
        Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.CLOSED)
        OrderInfo.objects.filter(pk=data['order_id']).update(order_status='CANCELED')
        self.run_cmd(self.answer(attempt, payment_results='1', payment_id='PLATE'), '--apply')
        order = self.order(data['order_id'])
        self.assertTrue(order.needs_review)
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)

    def test_amount_mismatch_in_query_goes_to_review(self):
        data, attempt, _ = self.prepared()
        self.run_cmd(self.answer(attempt, payment_results='1', payment_id='PX',
                                 order_amount='1.00'), '--apply')
        self.assertTrue(self.order(data['order_id']).needs_review)
        self.assertNotEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_pending_and_failed_answers(self):
        data, attempt, _ = self.prepared()
        self.run_cmd(self.answer(attempt, payment_results='-1', payment_id='PP'), '--apply')
        self.assertEqual(self.reload(attempt).state, Attempt.PENDING)
        self.run_cmd(self.answer(attempt, payment_results='0', payment_id='PP'), '--apply')
        self.assertEqual(self.reload(attempt).state, Attempt.FAILED)

    def test_not_found_closes_only_after_ttl_and_two_signed_answers(self):
        data, attempt, _ = self.prepared()
        nf = self.answer(attempt)
        for _ in range(3):                            # young: counted but never closed
            self.run_cmd(nf, '--apply')
        self.assertEqual(self.reload(attempt).state, Attempt.READY)
        self.age(attempt, 4)
        Attempt.objects.filter(pk=attempt.pk).update(not_found_count=0)
        self.run_cmd(nf, '--apply')
        self.assertEqual(self.reload(attempt).state, Attempt.READY)      # first answer only
        self.assertEqual(attempt.not_found_count, 1)
        self.run_cmd(nf, '--apply')
        self.assertEqual(self.reload(attempt).state, Attempt.CLOSED)
        self.assertIsNone(payments.cancellation_block_reason(self.order(data['order_id'])))
        self.assertIsNotNone(attempt.closed_at)

    def test_a_non_not_found_answer_resets_the_streak(self):
        data, attempt, _ = self.prepared()
        self.age(attempt, 4)
        self.run_cmd(self.answer(attempt), '--apply')
        self.run_cmd(self.answer(attempt, payment_results='-1', payment_id='PP'), '--apply')
        self.assertEqual(self.reload(attempt).not_found_count, 0)
        self.run_cmd(self.answer(attempt), '--apply')
        self.assertNotEqual(self.reload(attempt).state, Attempt.CLOSED)

    def test_attempt_with_a_payment_id_is_never_closed_by_not_found(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_status='-1', payment_authType='2', payment_id='PP')
        self.age(attempt, 10)
        Attempt.objects.filter(pk=attempt.pk).update(not_found_count=5)
        self.run_cmd(self.answer(attempt), '--apply')
        self.assertEqual(self.reload(attempt).state, Attempt.PENDING)

    def test_unknown_codes_change_nothing_money_related(self):
        for code in ('6', '99', ''):
            data, attempt, _ = self.prepared()
            out = self.run_cmd(self.answer(attempt, payment_results=code), '--apply')
            self.assertIn('UNKNOWN-CODE', out)
            self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
            self.assertIn(self.reload(attempt).state, (Attempt.UNKNOWN, Attempt.READY))
            self.assertIsNotNone(payments.cancellation_block_reason(self.order(data['order_id'])))
            Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.CLOSED)

    def test_lookup_failure_changes_nothing(self):
        data, attempt, _ = self.prepared()
        out = self.run_cmd(client.QueryError('response signature mismatch'), '--apply')
        self.assertIn('LOOKUP-FAILED', out)
        self.assertEqual(self.reload(attempt).state, Attempt.READY)

    def test_works_while_the_flag_is_off_but_needs_credentials(self):
        data, attempt, _ = self.prepared()
        with override_settings(OCEANPAYMENT_ENABLED=False):
            self.assertIn('NOT-FOUND', self.run_cmd(self.answer(attempt)))
        with override_settings(OCEANPAYMENT_SECURE_CODE_CARD=''):
            with self.assertRaises(CommandError):
                self.run_cmd(self.answer(attempt))


# ── configuration check / flag off ────────────────────────────────────────────

class ConfigCheckTests(SimpleTestCase):
    def test_disabled_flag_reports_nothing(self):
        with override_settings(OCEANPAYMENT_ENABLED=False, OCEANPAYMENT_ACCOUNT=''):
            self.assertEqual(oceanpayment_checks(None), [])

    def test_enabled_without_settings_is_an_error_naming_the_settings_not_values(self):
        with override_settings(**dict(FAKE, OCEANPAYMENT_SECURE_CODE_CARD='',
                                      OCEANPAYMENT_NOTICE_URL='http://insecure.example.test/n',
                                      OCEANPAYMENT_ENV='staging')):
            errors = [e for e in oceanpayment_checks(None) if isinstance(e, Error)]
        text = ' '.join(e.msg for e in errors)
        self.assertIn('OCEANPAYMENT_SECURE_CODE_CARD is not set', text)
        self.assertIn('OCEANPAYMENT_NOTICE_URL must be an https:// URL', text)
        self.assertIn('OCEANPAYMENT_ENV', text)
        self.assertNotIn(SECRET, text)

    def test_complete_configuration_is_clean(self):
        with override_settings(**FAKE):
            self.assertEqual(oceanpayment_checks(None), [])

    def test_production_refuses_local_urls(self):
        with override_settings(**dict(FAKE, OCEANPAYMENT_ENV='production',
                                      OCEANPAYMENT_NOTICE_URL='https://abc.ngrok.io/n')):
            self.assertTrue(any('public production URL' in e.msg for e in oceanpayment_checks(None)))

    def test_default_is_off(self):
        from django.conf import settings as s
        import importlib, os
        self.assertFalse(os.environ.get('OCEANPAYMENT_ENABLED'))
        self.assertFalse(s.OCEANPAYMENT_ENABLED)
        self.assertEqual(s.OCEANPAYMENT_ENV, 'sandbox')


class FlagOffTests(CheckoutBase):
    """With the flag at its default, nothing about checkout or PayPal changes."""

    def test_endpoints_fail_closed_and_paypal_still_works(self):
        self.assertFalse(config.enabled())
        data = self.pending()
        res = self.client.post(API + 'embedded/prepare',
                               {'order_id': data['order_id'], 'idempotency_key': 'k' * 12}, format='json')
        self.assertEqual((res.status_code, res.data['code']), (503, 'oceanpayment_disabled'))
        self.assertEqual(self.client.post(API + 'notice', data='<response/>',
                                          content_type='application/xml').status_code, 503)
        self.assertEqual(self.client.post(API + 'back', {}).status_code, 503)
        self.assertEqual(self.client.get(API + 'capabilities').data['enabled'], False)
        a, res = self.begin(data['order_id'])
        self.assertEqual(res.status_code, 200)
        res = self.attach(data['order_id'], a, paypal=pp_order(data['total_amount'],
                                                               data['order_number']))
        self.assertEqual(res.status_code, 200, res.content)
        confirm = self.confirm(data['order_id'], 'PP-TEST-1', pp_order(
            data['total_amount'], data['order_number'], status='COMPLETED'))
        self.assertEqual(confirm.status_code, 200, confirm.content)
        order = self.order(data['order_id'])
        self.assertEqual((order.payment_status, order.payment_type), ('PAID', 'paypal'))


# ── real PostgreSQL concurrency ───────────────────────────────────────────────

import threading                                                      # noqa: E402
from django.db import connections                                     # noqa: E402
from django.test import TransactionTestCase                           # noqa: E402
from rest_framework.test import APIClient                             # noqa: E402
from Order.paypal_testkit import CheckoutMixin                        # noqa: E402


@override_settings(**FAKE)
class ConcurrencyTests(CheckoutMixin, TransactionTestCase):
    """Two tabs racing: the OrderInfo row lock + the partial unique constraint give one winner."""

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
            except BaseException as exc:      # noqa: BLE001 - surfaced by the assertions
                results[i] = exc
            finally:
                connections.close_all()
        threads = [threading.Thread(target=run, args=(i, f), daemon=True) for i, f in enumerate(fns)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        return results

    def test_two_prepares_with_different_keys_create_one_attempt(self):
        data = self.pending()
        def go():
            return self._client().post(API + 'embedded/prepare', {
                'order_id': data['order_id'], 'idempotency_key': uuid.uuid4().hex}, format='json')
        a, b = self._race(go, go)
        self.assertEqual((a.status_code, b.status_code), (200, 200), (a, b))
        self.assertEqual(Attempt.objects.filter(order_id=data['order_id']).count(), 1)
        self.assertEqual(a.data['attempt_id'], b.data['attempt_id'])

    def test_card_prepare_and_paypal_begin_have_exactly_one_winner(self):
        for _ in range(3):
            data = self.pending()
            def card():
                return self._client().post(API + 'embedded/prepare', {
                    'order_id': data['order_id'], 'idempotency_key': uuid.uuid4().hex}, format='json')
            def paypal():
                return self._client().post('/api/order/begin_paypal_attempt', {
                    'order_id': data['order_id'], 'attempt_id': str(uuid.uuid4())}, format='json')
            c, p = self._race(card, paypal)
            order = OrderInfo.objects.get(pk=data['order_id'])
            card_won = Attempt.objects.filter(order=order).exists()
            paypal_won = bool(order.paypal_attempt_id)
            self.assertNotEqual(card_won, paypal_won, (c, p))     # exactly one
            self.assertEqual((c.status_code, p.status_code), (200, 409) if card_won else (409, 200))

    def test_two_concurrent_redeliveries_of_one_success_pay_once(self):
        data = self.pending()
        res = self._client().post(API + 'embedded/prepare', {
            'order_id': data['order_id'], 'idempotency_key': uuid.uuid4().hex}, format='json')
        attempt = Attempt.objects.get(pk=res.data['attempt_id'])
        helper = OceanBase('run')
        body = helper.xml(helper.fields(attempt, payment_id='PAY-RACE'))
        def post():
            return APIClient().post(API + 'notice', data=body, content_type='application/xml')
        with mock.patch.object(payments, 'finalize_paid_order') as fin:
            a, b = self._race(post, post)
        self.assertEqual((a.content, b.content), (b'receive-ok', b'receive-ok'))
        self.assertEqual(OrderPayment.objects.filter(order_id=data['order_id']).count(), 1)
        self.assertEqual(OrderInfo.objects.get(pk=data['order_id']).payment_status, 'PAID')
        self.assertEqual(fin.call_count, 1)

    def test_notice_racing_a_cancel_never_loses_the_money(self):
        data = self.pending()
        res = self._client().post(API + 'embedded/prepare', {
            'order_id': data['order_id'], 'idempotency_key': uuid.uuid4().hex}, format='json')
        attempt = Attempt.objects.get(pk=res.data['attempt_id'])
        helper = OceanBase('run')
        body = helper.xml(helper.fields(attempt, payment_id='PAY-RACE2'))
        def post():
            return APIClient().post(API + 'notice', data=body, content_type='application/xml')
        def cancel():
            return self._client().delete('/api/order/cancel_pending/%d' % data['order_id'])
        n, c = self._race(post, cancel)
        self.assertEqual(c.status_code, 409)                      # protected by the live attempt
        order = OrderInfo.objects.get(pk=data['order_id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)
