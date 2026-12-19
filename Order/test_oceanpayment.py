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

    def test_canonical_is_idempotent_and_equals_what_the_vendor_signs_for_the_sent_value(self):
        for raw in ('"x"', " 'x' ", '<a>', '  ', "''", '\t"a b"\n', "O'Brien", '"', ' " x " ',
                    '>>', ' <\x00', '\x0b"q"\x0b'):
            once = signatures.canonical(raw)
            self.assertEqual(signatures.canonical(once), once, repr(raw))
            self.assertEqual(signatures.normalize(once), once, repr(raw))   # vendor pass: no-op
        # the raw single vendor pass is NOT idempotent: that was the signing / sending gap
        self.assertNotEqual(signatures.normalize(signatures.normalize('"x"')),
                            signatures.normalize('"x"'))
        sent = signatures.normalize_fields(dict(self.REQ, billing_firstName='"Jane"',
                                                billing_lastName=" 'Doe' "))
        self.assertEqual((sent['billing_firstName'], sent['billing_lastName']), ('Jane', 'Doe'))
        vendor = sha(*[signatures.normalize(sent[n]) for n in signatures.REQUEST_FIELDS], SECRET)
        self.assertEqual(signatures.sign_request(sent, SECRET), vendor)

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

    def test_processing_instructions_are_rejected_but_the_xml_declaration_is_fine(self):
        for body in ('<?evil payload?><response><a>1</a></response>',
                     '<response><?evil x?><a>1</a></response>',
                     '<response><a>1</a></response><?trailing x?>'):
            with self.assertRaises(XmlRejected, msg=body):
                parse_flat_xml(body)
        _root, f = parse_flat_xml('<?xml version="1.0" encoding="UTF-8"?><response><a>1</a></response>')
        self.assertEqual(f, {'a': '1'})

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
        # The server-to-server status query is the ONLY thing that can settle a payment. By
        # default the fake Oceanpayment agrees with the last signed message built for a
        # reference (fields()); ``self.server[ref]`` scripts another answer or an exception.
        self.server, self._seen = {}, {}
        patcher = mock.patch('Order.oceanpayment.client.query_order',
                             side_effect=self.default_query)
        self.query_mock = patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def answer_from(f, **over):
        a = dict(account=f['account'], terminal=f['terminal'], order_number=f['order_number'],
                 order_currency=f['order_currency'], order_amount=f['order_amount'],
                 order_sourceUrl='', payment_id=f['payment_id'],
                 payment_results=f['payment_status'], payment_dateTime='',
                 auth_status=f['payment_authType'], refund_status='0', chargeBack_status='0',
                 duplicate_status='0')
        a.update(over)
        return a

    def default_query(self, ref):
        if ref in self.server:
            scripted = self.server[ref]
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        seen = self._seen.get(ref)
        if seen is None:
            raise client.QueryError('nothing scripted')
        return self.answer_from(seen)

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
        self._seen[f['order_number']] = f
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

    def test_other_key_while_one_attempt_is_live_is_refused_even_with_identical_billing(self):
        data = self.pending()
        _k, first = self.prepare(data['order_id'])
        _k, second = self.prepare(data['order_id'])
        self.assertEqual((second.status_code, second.data['code']), (409, 'payment_in_progress'))
        self.assertNotIn('params', second.data)
        self.assertEqual(Attempt.objects.count(), 1)

    def test_same_key_replay_refuses_when_the_order_total_changed(self):
        data, attempt, _ = self.prepared()
        OrderInfo.objects.filter(pk=data['order_id']).update(
            total_amount=Decimal(str(data['total_amount'])) + Decimal('5.00'))
        _k, res = self.prepare(data['order_id'], key=attempt.idempotency_key)
        self.assertEqual(res.status_code, 409)
        self.assertNotIn('params', res.data)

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

    def test_same_key_replay_rechecks_that_the_order_is_still_payable(self):
        data, attempt, _ = self.prepared()
        key = attempt.idempotency_key
        for label, change in (
                ('cancelled', dict(order_status='CANCELED')),
                ('needs review', dict(needs_review=True)),
                ('paypal marker', dict(paypal_attempt_id=uuid.uuid4())),
                ('paid', dict(payment_status='PAID'))):
            OrderInfo.objects.filter(pk=data['order_id']).update(**change)
            _k, res = self.prepare(data['order_id'], key=key)
            self.assertEqual(res.status_code, 409, label)
            self.assertNotIn('params', res.data, label)
            OrderInfo.objects.filter(pk=data['order_id']).update(
                order_status='PENDING', needs_review=False, paypal_attempt_id=None,
                payment_status='UNPAID')
        _k, res = self.prepare(data['order_id'], key=key)
        self.assertEqual(res.status_code, 200, res.content)

    def test_idempotency_key_is_bound_to_the_billing_details(self):
        data, attempt, res = self.prepared()
        key = attempt.idempotency_key
        _k, again = self.prepare(data['order_id'], key=key)               # same defaults: replay
        self.assertEqual(again.data['params'], res.data['params'])
        _k, other = self.prepare(data['order_id'], key=key, billing={'first_name': 'Someone',
                                                                    'last_name': 'Else'})
        self.assertEqual((other.status_code, other.data['code']), (409, 'idempotency_conflict'))
        self.assertNotIn('params', other.data)

    def test_other_key_with_different_billing_is_refused_instead_of_getting_old_parameters(self):
        data, attempt, res = self.prepared()
        _k, same = self.prepare(data['order_id'])                         # same details: reuse
        self.assertEqual(same.data['attempt_id'], res.data['attempt_id'])
        _k, other = self.prepare(data['order_id'], billing={'first_name': 'New', 'last_name': 'Name'})
        self.assertEqual((other.status_code, other.data['code']), (409, 'payment_in_progress'))
        self.assertNotIn('params', other.data)
        self.assertEqual(Attempt.objects.filter(order_id=data['order_id']).count(), 1)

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
        f = self.fields(attempt, payment_authType='2')
        self.server[attempt.merchant_ref] = self.answer_from(f, auth_status='0')   # a sale
        self.notice(f)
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
        for event in OceanPaymentEvent.objects.filter(outcome='non_transaction_notice'):
            self.assertFalse(event.verified)
            self.assertLessEqual(set(event.payload), set(service.UNVERIFIED_FIELDS))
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

    def test_success_notice_then_failed_query_stays_protected_in_review(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, payment_id='PAYCONTRA')
        self.server[attempt.merchant_ref] = self.answer_from(f, payment_results='0')
        mail.outbox = []
        self.notice(f)
        a = self.reload(attempt)
        self.assertEqual(a.state, Attempt.REVIEW)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        self.assertTrue(mail.outbox)
        # no cancellation, no retry
        self.assertEqual(payments.cancellation_block_reason(self.order(data['order_id'])),
                         'OCEAN_ATTEMPT')
        res = self.client.delete('/api/order/cancel_pending/%d' % data['order_id'])
        self.assertEqual(res.status_code, 409)
        _k, retry = self.prepare(data['order_id'])
        self.assertEqual(retry.status_code, 409)
        self.assertNotIn('params', retry.data)
        self.assertFalse(service.status_body(a)['retry_allowed'])
        # a repeated failed answer does not release it
        service.apply_query_result(attempt.pk, self.answer_from(f, payment_results='0'))
        self.assertEqual(self.reload(attempt).state, Attempt.REVIEW)

    def test_plain_failure_without_success_claim_still_fails(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_status='0')
        self.assertEqual(self.reload(attempt).state, Attempt.FAILED)

    def test_unverified_fields_are_sanitised_and_truncated(self):
        data, attempt, _ = self.prepared()
        self.notice(dict(notice_type='refund', order_number=attempt.merchant_ref,
                         payment_id='<b>' + 'X' * 200, push_dateTime='2026-12-18 10:00:00' + 'y' * 100,
                         payment_status='1' * 50, order_notes='n', signValue='0' * 64))
        p = OceanPaymentEvent.objects.get(attempt=attempt, verified=False).payload
        self.assertLessEqual(set(p), set(service.UNVERIFIED_FIELDS))
        self.assertNotIn('<', p['payment_id'])
        self.assertLessEqual(len(p['payment_id']), 50)
        self.assertLessEqual(len(p['push_dateTime']), 25)
        self.assertLessEqual(len(p['payment_status']), 3)

    def test_unverified_notices_store_no_card_data_are_capped_and_use_their_own_alert_budget(self):
        data, attempt, _ = self.prepared()
        for i in range(service.MAX_UNVERIFIED_EVENTS_PER_ATTEMPT + 15):
            self.notice(dict(notice_type='refund', order_number=attempt.merchant_ref,
                             payment_id='PAY-%d' % i, card_number='4111111111111111',
                             order_notes='<script>x</script>', signValue='0' * 64))
        events = OceanPaymentEvent.objects.filter(attempt=attempt, verified=False)
        self.assertEqual(events.count(), service.MAX_UNVERIFIED_EVENTS_PER_ATTEMPT)
        for event in events:
            self.assertNotIn('card_number', event.payload)
            self.assertNotIn('order_notes', event.payload)
        self.assertLessEqual(len(mail.outbox), service.ALERT_BUDGET['info'])
        # the flood did not use up the budget for payment incidents
        mail.outbox = []
        data2, a2, _ = self.prepared()
        self.send_notice(a2, order_amount='1.00', payment_amount='1.00')
        self.assertTrue(self.order(data2['order_id']).needs_review)
        self.assertTrue(mail.outbox)

    def test_verified_events_only_ever_hold_a_masked_card_number(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_id='PAY-CARD', card_number='4111111111111111')
        stored = [e.payload['card_number'] for e in OceanPaymentEvent.objects.all()
                  if 'card_number' in e.payload]
        self.assertTrue(stored)
        self.assertNotIn('4111111111111111', ' '.join(str(c) for c in stored))
        self.assertEqual(set(stored), {'***1111'})
        self.assertEqual(service._mask_card('411111***1111'), '411111***1111')
        self.assertEqual(service._mask_card('garbage'), '')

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

    def test_order_and_items_changed_together_after_prepare_is_quarantined(self):
        """A REAL change: another pair is attached and the order is repriced consistently, so the
        recalculated total equals the new order total (settlement_problems passes) while the
        gateway charged the OLD frozen amount. gateway == attempt != order now -> review."""
        from Order.service.order_service import OrderService
        data, attempt, _ = self.prepared()
        old_total = attempt.expected_amount
        order = OrderInfo.objects.get(pk=data['order_id'])
        extra = self.make_set('25.00')
        extra.order = order
        extra.save()
        OrderService.update_order_totals(order)
        OrderInfo.objects.filter(pk=order.pk).update(
            sub_total=order.sub_total, shipping_cost=order.shipping_cost,
            customs_fee=order.customs_fee, total_amount=order.total_amount)
        order.refresh_from_db()
        self.assertNotEqual(payments.expected_amount(order.total_amount), old_total)
        self.assertEqual(payments.settlement_problems(order), [])     # items and total agree
        self.send_notice(attempt, payment_id='PAY-CHG')
        order = self.order(data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)
        self.assertIn('prepared for %s' % old_total, order.review_note)
        pay = OrderPayment.objects.get(transaction_id='PAY-CHG')     # the money is recorded
        self.assertEqual(pay.transaction_amount, old_total)
        self.assertEqual(self.reload(attempt).state, Attempt.REVIEW)
        self.assertTrue(mail.outbox)

    def test_browser_return_replayed_to_the_notice_endpoint_cannot_mark_paid(self):
        """The result a browser holds (backUrl POST / SDK result) is signed with the SAME formula
        as a webhook notice. Posting it to /notice must not settle without an independently
        verified server-to-server answer."""
        data, attempt, _ = self.prepared()
        replay = self.fields(attempt, payment_id='PAY-REPLAY')        # status 1, valid signature
        scenarios = (
            ('query down', client.QueryError('down')),
            ('gateway says not found', self.answer_from(replay, payment_results='2', payment_id='',
                                                        order_amount='', order_currency='')),
            ('gateway says pending', self.answer_from(replay, payment_results='-1')),
            ('gateway says failed', self.answer_from(replay, payment_results='0')),
        )
        for label, answer in scenarios:
            self.server[attempt.merchant_ref] = answer
            res = self.notice(replay)
            self.assertEqual(res.content, b'receive-ok', label)
            order = self.order(data['order_id'])
            self.assertEqual(order.payment_status, 'UNPAID', label)
            self.assertEqual(OrderPayment.objects.count(), 0, label)
            self.assertIn(self.reload(attempt).state, (Attempt.PENDING, Attempt.REVIEW), label)
        # the signed claim itself was kept as evidence
        self.assertTrue(OceanPaymentEvent.objects.filter(
            source='notice', verified=True, payment_id='PAY-REPLAY').exists())
        self.assertEqual(self.reload(attempt).payment_id in ('', 'PAY-REPLAY'), True)

    def test_unconfirmed_success_notice_protects_the_attempt_until_reconcile_confirms(self):
        data, attempt, _ = self.prepared()
        replay = self.fields(attempt, payment_id='PAY-LATER')
        self.server[attempt.merchant_ref] = client.QueryError('down')
        self.notice(replay)
        self.assertEqual(self.reload(attempt).state, Attempt.PENDING)
        self.assertIsNotNone(payments.cancellation_block_reason(self.order(data['order_id'])))
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        # reconcile later gets the signed confirmation and settles through the same path
        out = io.StringIO()
        with mock.patch(ReconcileTests.CMD, return_value=self.answer_from(replay)):
            call_command('reconcile_oceanpayment', '--apply', '--min-age-minutes', '0',
                         stdout=out, stderr=io.StringIO())
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
        self.assertEqual(OrderPayment.objects.get().transaction_id, 'PAY-LATER')

    def test_a_query_that_contradicts_the_notice_wins(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, payment_id='PAY-X')
        self.server[attempt.merchant_ref] = self.answer_from(f, order_amount='1.00')
        self.notice(f)
        order = self.order(data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(order.needs_review)       # the verified answer names another amount

    def test_late_success_after_replacement_ocean_attempt_is_recorded_not_rolled_back(self):
        """A closes, B becomes the live attempt, then A's success arrives: the payment is
        recorded and BOTH the order and A are parked for staff, atomically (no constraint
        violation rolling the money back), and B stays visible."""
        data, a1, _ = self.prepared()
        Attempt.objects.filter(pk=a1.pk).update(state=Attempt.CLOSED, closed_at=timezone.now())
        _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 200, res.content)
        b = Attempt.objects.get(pk=res.data['attempt_id'])
        self.assertEqual(b.state, Attempt.READY)
        self.send_notice(a1, payment_id='PAY-A-LATE')
        order = self.order(data['order_id'])
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)
        self.assertTrue(order.needs_review)
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertEqual(self.reload(a1).state, Attempt.REVIEW)
        self.assertEqual(self.reload(b).state, Attempt.READY)
        self.assertIn('overlapping_attempt', order.review_note)
        self.assertTrue(mail.outbox)
        # B is still protected, and B paying later is a duplicate for staff, never a second "paid"
        self.send_notice(b, payment_id='PAY-B')
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 2)
        self.assertNotEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_late_success_with_a_paypal_attempt_on_the_order_is_recorded_for_review(self):
        data, a1, _ = self.prepared()
        Attempt.objects.filter(pk=a1.pk).update(state=Attempt.CLOSED, closed_at=timezone.now())
        OrderInfo.objects.filter(pk=data['order_id']).update(
            paypal_attempt_id=uuid.uuid4(), paypal_attempt_started_at=timezone.now())
        self.send_notice(a1, payment_id='PAY-A-LATE2')
        order = self.order(data['order_id'])
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)
        self.assertTrue(order.needs_review)
        self.assertIn('PayPal', order.review_note)
        self.assertEqual(self.reload(a1).state, Attempt.REVIEW)

    def test_review_attempts_do_not_occupy_the_single_active_slot_but_still_protect_the_order(self):
        data, a1, _ = self.prepared()
        Attempt.objects.filter(pk=a1.pk).update(state=Attempt.REVIEW)
        with transaction.atomic():      # a second ACTIVE attempt next to a REVIEW one is legal
            Attempt.objects.create(order_id=data['order_id'], merchant_ref='X-REVIEW-1',
                                   terminal='10000101', state=Attempt.READY,
                                   expected_amount=a1.expected_amount, idempotency_key='k-review-1')
        with self.assertRaises(IntegrityError), transaction.atomic():
            Attempt.objects.create(order_id=data['order_id'], merchant_ref='X-REVIEW-2',
                                   terminal='10000101', state=Attempt.PENDING,
                                   expected_amount=a1.expected_amount, idempotency_key='k-review-2')
        self.assertTrue(payments.live_ocean_attempt_exists(self.order(data['order_id'])))
        Attempt.objects.filter(order_id=data['order_id']).update(state=Attempt.REVIEW)
        self.assertTrue(payments.live_ocean_attempt_exists(self.order(data['order_id'])))
        _k, res = self.prepare(data['order_id'])          # a REVIEW attempt blocks a new card try
        self.assertEqual(res.status_code, 409)

    def test_success_with_refund_chargeback_or_duplicate_indicator_goes_to_review(self):
        for flag, value in (('refund_status', '1'), ('chargeBack_status', '1'),
                            ('duplicate_status', '2'), ('refund_status', ''),
                            ('duplicate_status', 'x')):
            mail.outbox = []
            data, attempt, _ = self.prepared()
            f = self.fields(attempt, payment_id='PAY-%s' % uuid.uuid4().hex[:8])
            self.server[attempt.merchant_ref] = self.answer_from(f, **{flag: value})
            self.notice(f)
            order = self.order(data['order_id'])
            self.assertNotEqual(order.payment_status, 'PAID', (flag, value))
            self.assertTrue(order.needs_review, (flag, value))
            self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1, (flag, value))
            self.assertEqual(self.reload(attempt).state, Attempt.REVIEW, (flag, value))
            self.assertTrue(mail.outbox)

    def test_query_success_never_invents_a_charged_amount(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, payment_id='PAY-NOAMT')
        answer = self.answer_from(f)
        self.assertNotIn('payment_amount', answer)
        self.server[attempt.merchant_ref] = answer
        self.notice(f)
        payment = OrderPayment.objects.get(transaction_id='PAY-NOAMT')
        self.assertNotIn('payment_amount', payment.payment_response['fields'])

    def test_query_answers_that_do_not_match_us_never_change_state(self):
        for result in ('0', '-1'):
            data, attempt, _ = self.prepared()
            f = self.fields(attempt, payment_status=result, payment_id='PAY-M')
            self.server[attempt.merchant_ref] = self.answer_from(f, terminal='99999999')
            self.notice(f)
            self.assertEqual(self.reload(attempt).state, Attempt.READY, result)
            self.server[attempt.merchant_ref] = self.answer_from(f, order_amount='1.00')
            self.notice(f)
            self.assertEqual(self.reload(attempt).state, Attempt.READY, result)

    def test_payment_row_conflicts_are_verified_not_assumed_to_be_duplicates(self):
        data, attempt, _ = self.prepared()
        # (a) an unrelated integrity failure with no conflicting row is retried, not swallowed
        with mock.patch.object(OrderPayment.objects, 'create', side_effect=IntegrityError('nope')):
            res = self.send_notice(attempt, payment_id='PAY-IE')
        self.assertEqual(res.status_code, 500)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        # (b) the id exists for ANOTHER order (race): quarantined, never treated as success_noop
        d2 = self.pending()
        other = OrderInfo.objects.get(pk=d2['order_id'])
        row = OrderPayment(transaction_id='PAY-IE', order=other, customer=other.customer,
                           payment_gateway=service.GATEWAY, payment_method='credit_card',
                           transaction_amount=Decimal('1.00'), currency='USD',
                           transaction_status='completed')
        real_filter = OrderPayment.objects.filter

        class Racy:     # the pre-check does not see the row, the insert then collides
            calls = 0

        def racy_filter(*a, **kw):
            qs = real_filter(*a, **kw)
            if kw.get('transaction_id') == 'PAY-IE' and not Racy.calls:
                Racy.calls += 1
                return qs.none()
            return qs
        row.save()
        with mock.patch.object(OrderPayment.objects, 'filter', side_effect=racy_filter):
            self.send_notice(attempt, payment_id='PAY-IE')
        self.assertNotEqual(self.order(data['order_id']).payment_status, 'PAID')
        self.assertEqual(self.reload(attempt).state, Attempt.REVIEW)
        self.assertEqual(OrderPayment.objects.filter(transaction_id='PAY-IE').count(), 1)
        self.assertTrue(mail.outbox)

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
            res = self.send_notice(attempt, payment_id='PAY-RB')
        self.assertEqual(res.status_code, 500)
        self.assertNotEqual(res.content, b'receive-ok')
        # nothing half-applied; the redelivery then works
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        self.assertEqual(self.send_notice(attempt).content, b'receive-ok')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_failure_inside_the_transaction_rolls_everything_back(self):
        data, attempt, _ = self.prepared()
        with mock.patch.object(payments, 'apply_settlement', side_effect=DatabaseError('boom')):
            res = self.send_notice(attempt, payment_id='PAY-RB')
        self.assertEqual(res.status_code, 500)
        self.assertEqual(OrderPayment.objects.count(), 0)
        self.assertEqual(self.order(data['order_id']).payment_status, 'UNPAID')
        # the claimed success was kept as protected evidence; the payment itself rolled back
        self.assertEqual(self.reload(attempt).state, Attempt.PENDING)
        self.assertTrue(OceanPaymentEvent.objects.filter(source='notice', verified=True).exists())
        self.assertEqual(self.send_notice(attempt, payment_id='PAY-RB').content,
                         b'receive-ok')                                       # redelivery settles
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_kill_switch_stops_new_payments_but_not_notice_back_or_status(self):
        data, attempt, _ = self.prepared()
        with override_settings(OCEANPAYMENT_ENABLED=False):
            _k, res = self.prepare(data['order_id'])
            self.assertEqual((res.status_code, res.data['code']), (503, 'oceanpayment_disabled'))
            self.assertEqual(self.client.get(API + 'capabilities').data['enabled'], False)
            res = self.send_notice(attempt, payment_id='PAY-KS')
            self.assertEqual((res.status_code, res.content), (200, b'receive-ok'))
            self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')
            status = self.client.get(API + 'status/%s' % attempt.id)
            self.assertEqual((status.status_code, status.data['outcome']), (200, 'paid'))
            res = self.client.post(API + 'back', self.fields(attempt, payment_id='PAY-KS'))
            self.assertEqual(res.status_code, 303)
        # without credentials nothing is processed (fail closed)
        with override_settings(OCEANPAYMENT_ENABLED=False, OCEANPAYMENT_SECURE_CODE_CARD=''):
            self.assertEqual(self.send_notice(attempt).status_code, 503)
            self.assertEqual(self.client.get(API + 'status/%s' % attempt.id).status_code, 503)
            self.assertEqual(self.client.post(API + 'back', {}).status_code, 503)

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
            res = self.client.post(API + 'back', self.fields(attempt, payment_status='1',
                                                              payment_id='PAY-Q1'))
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
                 payment_id='', payment_results='2', auth_status='0', payment_dateTime='',
                 refund_status='0', chargeBack_status='0', duplicate_status='0')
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

    def test_back_without_credentials_is_503(self):
        with override_settings(OCEANPAYMENT_ENABLED=False, OCEANPAYMENT_ACCOUNT=''):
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

    def test_status_without_credentials_is_503(self):
        data, attempt, _ = self.prepared()
        with override_settings(OCEANPAYMENT_ENABLED=False, OCEANPAYMENT_ACCOUNT=''):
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

class FakeResponse:
    """requests.Response stand-in: a status, a body that can only be read in chunks (so the
    size bound is exercised) and a record of how much was read."""

    def __init__(self, status_code=200, content=b'', chunk=1024):
        self.status_code, self.content, self.chunk, self.read, self.closed = (
            status_code, content, chunk, 0, False)

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.content), self.chunk):
            piece = self.content[i:i + self.chunk]
            self.read += len(piece)
            yield piece

    def close(self):
        self.closed = True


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
        return FakeResponse(200, body.encode())

    def test_verified_answer_and_request_shape(self):
        post = mock.Mock(return_value=self.reply())
        fields = client.query_order('ELW-1', post=post)
        self.assertEqual(fields['payment_results'], '2')
        (url,), kw = post.call_args
        self.assertEqual(url, 'https://test-query.oceanpayment.com/service/check/normal')
        self.assertEqual(kw['data']['signValue'], sha('100001', '10000101', 'ELW-1', SECRET))
        self.assertIn('timeout', kw)
        self.assertIs(kw['stream'], True)
        self.assertNotIn('secure', ' '.join(kw['data']).lower())

    def test_production_host(self):
        with override_settings(OCEANPAYMENT_ENV='production'):
            self.assertEqual(config.query_url(), 'https://query.oceanpayment.com/service/check/normal')

    def test_untrusted_answers_are_errors(self):
        bad_sig = self.reply()
        bad_sig.content = bad_sig.content.replace(b'<payment_results>2', b'<payment_results>1')
        for resp in (bad_sig, self.reply(order_number='OTHER'), FakeResponse(500, b''),
                     FakeResponse(200, b'<!DOCTYPE x><response/>'),
                     self.reply(account='555555')):
            with self.assertRaises(client.QueryError):
                client.query_order('ELW-1', post=mock.Mock(return_value=resp))
        import requests
        with self.assertRaises(client.QueryError):
            client.query_order('ELW-1', post=mock.Mock(side_effect=requests.Timeout()))

    def test_response_is_bounded_while_streaming_and_must_be_one_payment_info(self):
        big = FakeResponse(200, b'<response><paymentInfo>' + b'x' * 400000, chunk=8192)
        with self.assertRaises(client.QueryError):
            client.query_order('ELW-1', post=mock.Mock(return_value=big))
        self.assertLess(big.read, 100000)           # stopped long before the whole body
        self.assertTrue(big.closed)
        good = self.reply().content
        for body in (good.replace(b'<response>', b'<other>').replace(b'</response>', b'</other>'),
                     good.replace(b'</response>', b'<paymentInfo></paymentInfo></response>'),
                     b'<response></response>',
                     b'<response><account>100001</account></response>'):
            with self.assertRaises(client.QueryError, msg=body[:40]):
                client.query_order('ELW-1', post=mock.Mock(return_value=FakeResponse(200, body)))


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
                 payment_id='', payment_results='2', auth_status='0', payment_dateTime='',
                 refund_status='0', chargeBack_status='0', duplicate_status='0')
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

    def nf_run(self, attempt, minutes_ago=None):
        """One reconcile run answering "not found"; first rewinds the previous counted answer."""
        if minutes_ago is not None:
            Attempt.objects.filter(pk=attempt.pk).update(
                last_not_found_at=timezone.now() - datetime.timedelta(minutes=minutes_ago))
        self.run_cmd(self.answer(attempt), '--apply')
        return self.reload(attempt)

    def test_not_found_is_counted_only_after_ttl_and_spaced_and_never_released_by_default(self):
        data, attempt, _ = self.prepared()
        for _ in range(3):                                # young: never counted
            self.assertEqual(self.nf_run(attempt).not_found_count, 0)
        self.age(attempt, 4)
        self.assertEqual(self.nf_run(attempt).not_found_count, 1)      # first counted answer
        self.assertEqual(self.nf_run(attempt).not_found_count, 1)      # too soon: not counted
        mail.outbox = []
        a = self.nf_run(attempt, minutes_ago=31)                       # spaced: second answer
        self.assertEqual(a.not_found_count, 2)
        # automatic release is OFF by default: still protected, staff told once
        self.assertEqual(a.state, Attempt.READY)
        self.assertIsNotNone(payments.cancellation_block_reason(self.order(data['order_id'])))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('may be released', mail.outbox[0].subject)

    @override_settings(OCEANPAYMENT_AUTO_RELEASE_ENABLED=True)
    def test_auto_release_when_enabled_needs_two_spaced_post_ttl_reconcile_answers(self):
        data, attempt, _ = self.prepared()
        nf = self.answer(attempt)
        for _ in range(3):
            self.run_cmd(nf, '--apply')
        self.assertEqual(self.reload(attempt).state, Attempt.READY)     # young
        self.age(attempt, 4)
        self.assertEqual(self.nf_run(attempt).state, Attempt.READY)     # first answer only
        self.assertEqual(self.nf_run(attempt).state, Attempt.READY)     # too soon
        a = self.nf_run(attempt, minutes_ago=31)
        self.assertEqual(a.state, Attempt.CLOSED)
        self.assertIsNone(payments.cancellation_block_reason(self.order(data['order_id'])))
        self.assertIsNotNone(a.closed_at)

    @override_settings(OCEANPAYMENT_AUTO_RELEASE_ENABLED=True)
    def test_browser_back_and_notice_queries_never_count_towards_release(self):
        data, attempt, _ = self.prepared()
        self.age(attempt, 10)
        Attempt.objects.filter(pk=attempt.pk).update(not_found_count=1)
        nf = self.answer(attempt)
        for source in ('back', 'notice'):
            self.assertEqual(service.apply_query_result(attempt.pk, nf, source=source), 'not_found')
        self.assertEqual(self.reload(attempt).not_found_count, 1)
        self.assertEqual(self.reload(attempt).state, Attempt.READY)

    @override_settings(OCEANPAYMENT_AUTO_RELEASE_ENABLED=True)
    def test_attempts_with_prior_evidence_are_never_auto_released(self):
        for evidence in ('back_event', 'notice_event', 'payment_id', 'pending'):
            data, attempt, _ = self.prepared()
            self.age(attempt, 10)
            if evidence == 'back_event':
                back = self.fields(attempt)
                self.server[attempt.merchant_ref] = client.QueryError('x')
                self.client.post(API + 'back', back)
            elif evidence == 'notice_event':
                self.server[attempt.merchant_ref] = client.QueryError('x')
                self.send_notice(attempt, payment_status='0', payment_id='')
                Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.READY)
            elif evidence == 'payment_id':
                Attempt.objects.filter(pk=attempt.pk).update(payment_id='PAY-E')
            else:
                Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.PENDING)
            Attempt.objects.filter(pk=attempt.pk).update(
                not_found_count=1, last_not_found_at=timezone.now() - datetime.timedelta(hours=2))
            self.run_cmd(self.answer(attempt), '--apply')
            a = self.reload(attempt)
            self.assertIn(a.state, (Attempt.READY, Attempt.PENDING), evidence)
            self.assertEqual(a.not_found_count, 1, evidence)

    def test_a_non_not_found_answer_resets_the_streak(self):
        data, attempt, _ = self.prepared()
        self.age(attempt, 4)
        self.run_cmd(self.answer(attempt), '--apply')
        self.assertEqual(self.reload(attempt).not_found_count, 1)
        self.run_cmd(self.answer(attempt, payment_results='-1', payment_id='PP'), '--apply')
        self.assertEqual(self.reload(attempt).not_found_count, 0)

    def test_attempt_with_a_payment_id_is_never_closed_by_not_found(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_status='-1', payment_authType='2', payment_id='PP')
        self.assertEqual(self.reload(attempt).state, Attempt.PENDING)
        self.age(attempt, 10)
        Attempt.objects.filter(pk=attempt.pk).update(not_found_count=5)
        with override_settings(OCEANPAYMENT_AUTO_RELEASE_ENABLED=True):
            self.run_cmd(self.answer(attempt), '--apply')
        self.assertEqual(self.reload(attempt).state, Attempt.PENDING)

    def test_manual_release_is_staff_only_and_refuses_attempts_with_money_evidence(self):
        data, attempt, _ = self.prepared()
        self.assertTrue(service.manual_release(attempt.pk, 'staff'))
        a = self.reload(attempt)
        self.assertEqual(a.state, Attempt.CLOSED)
        self.assertIn('released by staff', a.note)
        self.assertIsNone(payments.cancellation_block_reason(self.order(data['order_id'])))
        d2, a2, _ = self.prepared()
        Attempt.objects.filter(pk=a2.pk).update(payment_id='PAY-Z')
        self.assertFalse(service.manual_release(a2.pk, 'staff'))
        d3, a3, _ = self.prepared()
        Attempt.objects.filter(pk=a3.pk).update(state=Attempt.REVIEW)
        self.assertFalse(service.manual_release(a3.pk, 'staff'))

    def test_manual_release_refuses_pending_and_attempts_with_recorded_success_events(self):
        # success notice + query outage: PENDING, success event recorded, NO payment_id on the attempt
        data, attempt, _ = self.prepared()
        self.server[attempt.merchant_ref] = client.QueryError('down')
        self.send_notice(attempt)
        a = self.reload(attempt)
        self.assertEqual(a.state, Attempt.PENDING)
        self.assertEqual(a.payment_id, '')
        self.assertTrue(a.events.exists())
        self.assertFalse(service.manual_release(attempt.pk, 'staff'))
        self.assertEqual(self.reload(attempt).state, Attempt.PENDING)
        # even if forced back to READY, the recorded event blocks the release
        Attempt.objects.filter(pk=attempt.pk).update(state=Attempt.READY)
        self.assertFalse(service.manual_release(attempt.pk, 'staff'))
        self.assertEqual(self.reload(attempt).state, Attempt.READY)

    def test_success_with_refund_indicator_found_by_reconcile_goes_to_review(self):
        data, attempt, _ = self.prepared()
        self.run_cmd(self.answer(attempt, payment_results='1', payment_id='PREF',
                                 refund_status='1'), '--apply')
        order = self.order(data['order_id'])
        self.assertTrue(order.needs_review)
        self.assertNotEqual(order.payment_status, 'PAID')

    def test_reconcile_checks_least_recently_checked_first_and_reserves_room_for_late(self):
        old_stuck = []
        for i in range(6):          # six live attempts that were all checked a while ago
            data, a, _ = self.prepared()
            Attempt.objects.filter(pk=a.pk).update(
                last_checked_at=timezone.now() - datetime.timedelta(minutes=10 + i))
            old_stuck.append(a)
        data, never_checked, _ = self.prepared()          # newest, never checked
        # late attempts: closed 1 day ago (created long ago), and one closed 30 days ago
        d_l, late, _ = self.prepared()
        Attempt.objects.filter(pk=late.pk).update(
            state=Attempt.CLOSED, created_at=timezone.now() - datetime.timedelta(days=40),
            closed_at=timezone.now() - datetime.timedelta(days=1))
        d_o, too_old, _ = self.prepared()
        Attempt.objects.filter(pk=too_old.pk).update(
            state=Attempt.CLOSED, created_at=timezone.now() - datetime.timedelta(days=2),
            closed_at=timezone.now() - datetime.timedelta(days=30))
        asked = []

        def fake(ref):
            asked.append(ref)
            raise client.QueryError('down')
        with mock.patch(self.CMD, side_effect=fake):
            call_command('reconcile_oceanpayment', '--apply', '--min-age-minutes', '0',
                         '--limit', '4', stdout=io.StringIO(), stderr=io.StringIO())
        # 4 slots: 1 reserved for late (window counted from closed_at), the never-checked one
        # first among the live ones, then the least recently checked
        self.assertEqual(len(asked), 4)
        self.assertIn(late.merchant_ref, asked)
        self.assertNotIn(too_old.merchant_ref, asked)
        self.assertEqual(asked[0], never_checked.merchant_ref)
        self.assertEqual(asked[1:3], [old_stuck[5].merchant_ref, old_stuck[4].merchant_ref])
        # failed lookups still count as checks, so the next run moves on to other attempts
        asked.clear()
        with mock.patch(self.CMD, side_effect=fake):
            call_command('reconcile_oceanpayment', '--apply', '--min-age-minutes', '0',
                         '--limit', '4', stdout=io.StringIO(), stderr=io.StringIO())
        self.assertNotIn(never_checked.merchant_ref, asked[:3])
        self.assertIn(old_stuck[3].merchant_ref, asked)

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
        self.assertEqual(sorted((a.status_code, b.status_code)), [200, 409], (a, b))
        loser = a if a.status_code == 409 else b
        self.assertEqual(loser.data['code'], 'payment_in_progress')
        self.assertNotIn('params', loser.data)
        self.assertEqual(Attempt.objects.filter(order_id=data['order_id']).count(), 1)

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
        helper._seen = {}
        f = helper.fields(attempt, payment_id='PAY-RACE')
        body = helper.xml(f)
        def post():
            return APIClient().post(API + 'notice', data=body, content_type='application/xml')
        with mock.patch.object(payments, 'finalize_paid_order') as fin, mock.patch(
                'Order.oceanpayment.client.query_order', return_value=helper.answer_from(f)):
            a, b = self._race(post, post)
        self.assertEqual((a.content, b.content), (b'receive-ok', b'receive-ok'))
        self.assertEqual(OrderPayment.objects.filter(order_id=data['order_id']).count(), 1)
        self.assertEqual(OrderInfo.objects.get(pk=data['order_id']).payment_status, 'PAID')
        self.assertEqual(fin.call_count, 1)

    def test_concurrent_not_found_answers_are_counted_once(self):
        data = self.pending()
        res = self._client().post(API + 'embedded/prepare', {
            'order_id': data['order_id'], 'idempotency_key': uuid.uuid4().hex}, format='json')
        attempt = Attempt.objects.get(pk=res.data['attempt_id'])
        Attempt.objects.filter(pk=attempt.pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=10))
        answer = dict(account='100001', terminal=attempt.terminal, order_number=attempt.merchant_ref,
                      order_currency='', order_amount='', payment_id='', payment_results='2',
                      auth_status='0')
        with override_settings(OCEANPAYMENT_AUTO_RELEASE_ENABLED=True):
            def go():
                return service.apply_query_result(attempt.pk, answer, source='reconcile')
            results = self._race(go, go, go)
        attempt.refresh_from_db()
        self.assertEqual(attempt.not_found_count, 1)
        self.assertEqual(attempt.state, Attempt.READY)
        self.assertEqual(sorted(results), ['not_found', 'not_found_too_soon', 'not_found_too_soon'])

    def test_notice_racing_a_cancel_never_loses_the_money(self):
        data = self.pending()
        res = self._client().post(API + 'embedded/prepare', {
            'order_id': data['order_id'], 'idempotency_key': uuid.uuid4().hex}, format='json')
        attempt = Attempt.objects.get(pk=res.data['attempt_id'])
        helper = OceanBase('run')
        helper._seen = {}
        f = helper.fields(attempt, payment_id='PAY-RACE2')
        body = helper.xml(f)
        def post():
            return APIClient().post(API + 'notice', data=body, content_type='application/xml')
        def cancel():
            return self._client().delete('/api/order/cancel_pending/%d' % data['order_id'])
        with mock.patch('Order.oceanpayment.client.query_order', return_value=helper.answer_from(f)):
            n, c = self._race(post, cancel)
        self.assertEqual(c.status_code, 409)                      # protected by the live attempt
        order = OrderInfo.objects.get(pk=data['order_id'])
        self.assertEqual(order.payment_status, 'PAID')
        self.assertEqual(OrderPayment.objects.filter(order=order).count(), 1)
