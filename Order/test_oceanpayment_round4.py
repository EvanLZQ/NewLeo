"""Oceanpayment, answers of 2026-12-21: authoritative order_amount, hard USD lock, billing
normalisation + sanctions, tolerant / bounded backUrl receiver, no manual release.
FAKE credentials only; the status query is always mocked."""
import json
from urllib.parse import urlencode

from django.contrib import admin
from django.core import mail
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import URLPattern, URLResolver, get_resolver
from unittest import mock

from Order import payments
from Order.models import OceanPaymentAttempt as Attempt
from Order.oceanpayment import billing, service, views
from Order.test_oceanpayment import API, FAKE, SECRET, OceanBase


def alerts():
    return [m for m in mail.outbox if 'Oceanpayment' in m.subject]


# ── 1. order_amount is authoritative ──────────────────────────────────────────

@override_settings(**FAKE)
class AuthoritativeAmount(OceanBase):
    def test_missing_empty_or_null_payment_amount_still_pays_without_alert(self):
        for value in ('', 'null', ' NULL ', 'None', ...):
            data, attempt, _ = self.prepared()
            f = self.fields(attempt, **({} if value is ... else {'payment_amount': value}))
            if value is ...:
                f.pop('payment_amount')
            self.notice(f)
            order = self.order(data['order_id'])
            self.assertEqual((order.payment_status, order.needs_review), ('PAID', False), value)
            self.assertEqual(self.reload(attempt).state, Attempt.SUCCEEDED)
            self.assertEqual(alerts(), [], value)
            mail.outbox = []

    def test_query_only_confirmation_has_no_payment_amount_and_pays(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, payment_amount='')
        outcome = service.apply_query_result(attempt.pk, self.answer_from(f))
        self.assertEqual(outcome, 'paid')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_present_equal_payment_amount_pays(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt)           # fields() carries the matching payment_amount
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_present_payment_amount_that_differs_is_a_real_mismatch(self):
        for value in ('1.00', 'abc', '0.00'):
            data, attempt, _ = self.prepared()
            self.send_notice(attempt, payment_amount=value)
            order = self.order(data['order_id'])
            self.assertNotEqual(order.payment_status, 'PAID', value)
            self.assertTrue(order.needs_review, value)
            self.assertTrue(alerts(), value)

    def test_later_claim_with_null_amount_is_silent_but_a_differing_one_is_flagged(self):
        data, a, _ = self.prepared()
        self.send_notice(a, payment_id='PX1')
        mail.outbox = []
        self.send_notice(a, payment_id='PX1', payment_amount='null')
        self.assertFalse(self.order(data['order_id']).needs_review)
        self.assertEqual(alerts(), [])
        self.send_notice(a, payment_id='PX1', payment_amount='2.00')
        self.assertTrue(self.order(data['order_id']).needs_review)
        self.assertTrue(alerts())

    def test_gateway_order_amount_other_than_expected_still_blocks(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, order_amount='1.00', payment_amount='')
        self.assertNotEqual(self.order(data['order_id']).payment_status, 'PAID')


# ── 2. hard USD lock ──────────────────────────────────────────────────────────

class IsUsd(SimpleTestCase):
    def test_only_usd(self):
        for ok in ('USD', 'usd', ' USD '):
            self.assertTrue(service.is_usd(ok), ok)
        for bad in ('', None, 'EUR', 'CAD', 'US', 'USDT', 'US D', 840, '0'):
            self.assertFalse(service.is_usd(bad), bad)


@override_settings(**FAKE)
class UsdLock(OceanBase):
    def test_prepare_always_uses_usd(self):
        data, attempt, res = self.prepared()
        self.assertEqual((attempt.currency, res.data['currency'], res.data['params']['order_currency']),
                         ('USD', 'USD', 'USD'))

    def test_prepare_refuses_when_the_store_currency_is_not_usd(self):
        data = self.pending()
        with mock.patch.object(payments, 'ORDER_CURRENCY', 'EUR'):
            _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'currency_not_supported')
        self.assertEqual(Attempt.objects.count(), 0)

    def test_params_are_never_built_for_a_non_usd_attempt(self):
        data, attempt, _ = self.prepared()
        Attempt.objects.filter(pk=attempt.pk).update(currency='EUR')
        with self.assertRaises(service.ServiceError) as cm:
            service.build_params(self.reload(attempt))
        self.assertEqual(cm.exception.code, 'currency_not_supported')

    def test_signed_non_usd_notice_never_pays_and_alerts(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, order_currency='EUR')
        order = self.order(data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(any('non-USD' in m.subject for m in mail.outbox))
        self.assertNotEqual(self.reload(attempt).state, Attempt.SUCCEEDED)

    def test_status_query_with_non_usd_success_is_parked_for_review(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt)
        outcome = service.apply_query_result(
            attempt.pk, self.answer_from(f, order_currency='EUR'), source='reconcile')
        self.assertNotEqual(outcome, 'paid')
        order = self.order(data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertTrue(any('non-USD' in m.subject for m in mail.outbox))

    def test_status_query_with_non_usd_failure_is_not_applied(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, payment_status='0')
        service.apply_query_result(attempt.pk, self.answer_from(
            f, order_currency='EUR', payment_results='0'), source='reconcile')
        self.assertEqual(self.reload(attempt).state, Attempt.READY)

    def test_non_usd_back_is_ignored_and_alerts(self):
        data, attempt, _ = self.prepared()
        res = self.client.post(API + 'back', self.fields(attempt, order_currency='CAD'))
        self.assertEqual(res.status_code, 303)
        self.assertNotIn('attempt=', res['Location'])
        self.assertNotEqual(self.order(data['order_id']).payment_status, 'PAID')
        self.assertTrue(any('non-USD' in m.subject for m in mail.outbox))


# ── 3. billing normalisation + sanctions ──────────────────────────────────────

class BillingRules(SimpleTestCase):
    def test_transliteration(self):
        for raw, want in (('Montréal', 'Montreal'), ('Québec', 'Quebec'), ('Straße', 'Strasse'),
                          ('Ørsted', 'Orsted'), ('Łódź', 'Lodz'), ('Åse', 'Ase'),
                          ('Æble', 'AEble'), ('São Paulo', 'Sao Paulo'), ('Zoë', 'Zoe'),
                          ('Dvořák', 'Dvorak'), ('O’Brien', "O'Brien"), ('a–b', 'a-b'),
                          ('x y', 'x y'), ('İstanbul', 'Istanbul')):
            self.assertEqual(billing.transliterate(raw), want, raw)
            self.assertFalse(billing.non_ascii(billing.transliterate(raw)), raw)

    def test_non_latin_survives_transliteration_and_is_detected(self):
        for raw in ('北京', 'Москва', 'القاهرة', 'ソウル', 'Tokyo 東京', '😀'):
            self.assertTrue(billing.non_ascii(billing.transliterate(raw)), raw)

    def test_countries(self):
        for raw, want in (('US', 'US'), ('ca', 'CA'), ('Canada', 'CA'), ('United States', 'US'),
                          (' united states of america ', 'US'), ('USA', 'US'),
                          ('United Kingdom', 'GB'), ('Russia', 'RU'), ('Kosovo', 'XK'),
                          ('XK', 'XK'), ('Côte', '')):
            self.assertEqual(billing.resolve_country(raw), want, raw)
        for raw in ('', 'ZZ', 'Narnia', '1A', 'U'):
            self.assertEqual(billing.resolve_country(raw), '', raw)

    def test_states(self):
        for country, raw, want in (
                ('CA', 'Quebec', 'QC'), ('CA', 'Québec', 'QC'), ('CA', 'qc', 'QC'),
                ('CA', 'Ontario (ON)', 'ON'), ('CA', 'British Columbia', 'BC'),
                ('US', 'California', 'CA'), ('US', 'new york', 'NY'), ('US', 'NY', 'NY'),
                ('US', 'Texas (TX)', 'TX'), ('US', 'District of Columbia', 'DC'),
                ('AU', 'New South Wales', 'NSW'), ('GB', 'en', 'EN'), ('DE', 'BY', 'BY')):
            self.assertEqual(billing.resolve_state(country, raw), want, (country, raw))
        for country, raw in (('US', 'Atlantis'), ('CA', 'NY'), ('US', 'ON'), ('GB', 'Greater London'),
                             ('CA', ''), ('US', 'Ontario (ON)')):
            self.assertEqual(billing.resolve_state(country, raw), '', (country, raw))

    def test_sanctioned_countries_all_blocked(self):
        for code in 'IR KP MM CU SY SS SD RU BY VE SO LY YE CD AF'.split():
            with self.assertRaises(billing.BillingError) as cm:
                billing.check_sanctions(code, '', [])
            self.assertEqual(cm.exception.code, billing.COUNTRY_SANCTIONED, code)
        billing.check_sanctions('US', 'NY', [('city', 'Sudbury'), ('address', '1 Cuba St')])

    def test_sanctioned_regions_by_text_code_and_xk(self):
        for field_text in ('Simferopol, Crimea', 'CRIMEA', 'crimean peninsula', 'Sevastopol',
                           'Donetsk', 'Luhansk', 'Lugansk', 'Zaporizhzhia', 'Zaporozhye',
                           'Kherson', 'Kosovo', 'Pristina, KOSOVO', 'Gaza Strip', 'Gaza City'):
            country = 'PS' if 'Gaza' in field_text else (
                'RS' if 'osovo' in field_text.lower() else 'UA')
            with self.assertRaises(billing.BillingError) as cm:
                billing.check_sanctions(country, 'XX', [('city', field_text)])
            self.assertEqual(cm.exception.code, billing.REGION_SANCTIONED, field_text)
        with self.assertRaises(billing.BillingError):
            billing.check_sanctions('XK', '', [])
        for state in ('43', 'UA-43', '14', '09', '23', '65', '40'):
            with self.assertRaises(billing.BillingError, msg=state):
                billing.check_sanctions('UA', state, [])
        with self.assertRaises(billing.BillingError):
            billing.check_sanctions('PS', 'GZA', [])
        billing.check_sanctions('US', '14', [])        # a bare code only counts for its country
        billing.check_sanctions('UA', '46', [('city', 'Lviv')])


@override_settings(**FAKE)
class BillingAtPrepare(OceanBase):
    def go(self, **billing_fields):
        data = self.pending()
        _k, res = self.prepare(data['order_id'], billing=billing_fields)
        return res

    BASE = dict(first_name='Jane', last_name='Doe', email='j@example.com', country='CA',
                state='QC', city='Montreal', address='1 Rue Main', zip='H2X 1Y4')

    def ok(self, **over):
        res = self.go(**{**self.BASE, **over})
        self.assertEqual(res.status_code, 200, res.content)
        return res.data['params']

    def refused(self, code, field=None, **over):
        res = self.go(**{**self.BASE, **over})
        self.assertEqual(res.status_code, 400, res.content)
        self.assertEqual(res.data['code'], code)
        if field:
            self.assertIn(field, res.data['fields'])
        self.assertEqual(Attempt.objects.count(), 0)          # nothing registered, nothing signed
        return res

    def test_accents_are_transliterated_in_the_sent_and_signed_values(self):
        p = self.ok(first_name='Zoë', last_name='Müller-Straße', city='Montréal',
                    address='12 Rue de l’Église', state='Québec')
        self.assertEqual((p['billing_firstName'], p['billing_lastName'], p['billing_city']),
                         ('Zoe', 'Muller-Strasse', 'Montreal'))
        self.assertEqual(p['billing_state'], 'QC')
        self.assertEqual(p['billing_address'], '12 Rue de l Eglise')   # ' is never sent (vendor rule)
        for key, value in p.items():
            self.assertFalse(billing.non_ascii(value), key)

    def test_country_and_state_names_become_codes(self):
        p = self.ok(country='Canada', state='Quebec')
        self.assertEqual((p['billing_country'], p['billing_state']), ('CA', 'QC'))
        p = self.ok(country='United States', state='California')
        self.assertEqual((p['billing_country'], p['billing_state']), ('US', 'CA'))

    def test_shipping_fallback_with_labelled_state_works(self):
        data = self.pending()
        _k, res = self.prepare(data['order_id'])
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(len(res.data['params']['billing_state']), 2)

    def test_non_latin_text_is_refused_with_a_structured_error(self):
        for field in ('first_name', 'last_name', 'city', 'address'):
            res = self.refused('billing_unsupported_characters', field, **{field: '北京市朝阳区'})
            self.assertIn('Latin', res.data['error'])
        self.refused('billing_unsupported_characters', 'state', country='CN', state='北京')

    def test_unresolvable_state_is_refused(self):
        self.refused('billing_state_unresolved', 'state', country='US', state='Atlantis')
        self.refused('billing_state_unresolved', 'state', country='CA', state='NY')
        self.refused('billing_state_unresolved', 'state', country='GB', state='Greater London')

    def test_invalid_country_is_refused(self):
        self.refused('billing_country_invalid', 'country', country='Narnia')

    def test_sanctioned_countries_are_refused_by_code_and_by_name(self):
        for code in 'IR KP MM CU SY SS SD RU BY VE SO LY YE CD AF'.split():
            self.refused('billing_country_sanctioned', 'country', country=code, state='AB')
        self.refused('billing_country_sanctioned', 'country', country='Russia', state='MOW')
        self.refused('billing_country_sanctioned', 'country', country='  iran ', state='TEH')

    def test_sanctioned_regions_are_refused(self):
        self.refused('billing_region_sanctioned', 'country', country='XK', state='PR')
        self.refused('billing_region_sanctioned', 'country', country='Kosovo', state='PR')
        self.refused('billing_region_sanctioned', 'city', country='UA', state='KY', city='Simferopol, CRIMEA')
        self.refused('billing_region_sanctioned', 'address', country='UA', state='KY',
                     address='1 Lenina, Sevastopol')
        self.refused('billing_region_sanctioned', 'state', country='UA', state='43')
        self.refused('billing_region_sanctioned', 'state', country='UA', state='Donetsk')
        self.refused('billing_region_sanctioned', 'city', country='UA', state='KY', city='kherson')
        self.refused('billing_region_sanctioned', 'city', country='PS', state='WE', city='Gaza')
        self.refused('billing_region_sanctioned', 'address', country='UA', state='KY',
                     address='5 Zaporizhzhia Ave')

    def test_sanctions_message_wins_over_charset_message(self):
        self.refused('billing_country_sanctioned', 'country', country='RU', state='MOW',
                     city='Москва')

    def test_normal_addresses_are_not_blocked(self):
        self.ok(city='Sudbury', address='1 Cuba Street')
        self.ok(country='UA', state='KV', city='Kyiv')


@override_settings(**FAKE)
class ResolveBillingUnit(OceanBase):
    def test_missing_state_everywhere_is_invalid_request(self):
        order = self.order(self.pending()['order_id'])
        order.address.province_state = ''
        with self.assertRaises(service.ServiceError) as cm:
            service.resolve_billing(order, {'first_name': 'A', 'last_name': 'B', 'country': 'US'},
                                    '1.1.1.1')
        self.assertEqual(cm.exception.code, 'invalid_request')
        self.assertIn('state', cm.exception.extra['fields'])


# ── 4. backUrl receiver ───────────────────────────────────────────────────────

@override_settings(**FAKE)
class BackReceiver(OceanBase):
    URL = API + 'back'

    def settled_by(self, post):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt)       # (a fresh payment id per call)
        res = post(f)
        self.assertEqual(res.status_code, 303)
        self.assertIn('attempt=%s' % attempt.id, res['Location'])
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_urlencoded_form(self):
        self.settled_by(lambda f: self.client.post(
            self.URL, urlencode(f), content_type='application/x-www-form-urlencoded'))

    def test_urlencoded_form_with_charset(self):
        self.settled_by(lambda f: self.client.post(
            self.URL, urlencode(f), content_type='application/x-www-form-urlencoded; charset=UTF-8'))

    def test_json_body(self):
        self.settled_by(lambda f: self.client.post(
            self.URL, json.dumps(f), content_type='application/json'))

    def test_multipart_form(self):
        self.settled_by(lambda f: self.client.post(self.URL, f))

    def test_form_without_or_with_odd_content_type(self):
        for ctype in ('', 'text/plain', 'application/octet-stream', 'text/html'):
            self.settled_by(lambda f, c=ctype: self.client.generic(
                'POST', self.URL, urlencode(f), content_type=c))

    def test_json_with_wrong_or_missing_content_type(self):
        for ctype in ('', 'text/plain', 'application/x-www-form-urlencoded'):
            self.settled_by(lambda f, c=ctype: self.client.generic(
                'POST', self.URL, json.dumps(f), content_type=c))

    def test_json_numbers_and_nulls_are_tolerated(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, payment_id='PB2')
        body = dict(f, payment_status=1, payment_risk=None)
        res = self.client.post(self.URL, json.dumps(body), content_type='application/json')
        self.assertEqual(res.status_code, 303)
        self.assertIn('attempt=', res['Location'])

    def test_garbage_bodies_redirect_without_attempt_and_without_error(self):
        for body, ctype in ((b'', ''), (b'\xff\xfe\x00', 'application/json'), (b'{"a":', 'application/json'),
                            (b'[1,2,3]', 'application/json'), (b'a=b&c', ''), (b'null', 'application/json')):
            res = self.client.generic('POST', self.URL, body, content_type=ctype)
            self.assertEqual(res.status_code, 303, body)
            self.assertNotIn('attempt=', res['Location'])

    def test_bad_signature_is_not_trusted_in_any_format(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, payment_id='PB3')
        f['signValue'] = '0' * 64
        for res in (self.client.post(self.URL, urlencode(f),
                                     content_type='application/x-www-form-urlencoded'),
                    self.client.post(self.URL, json.dumps(f), content_type='application/json')):
            self.assertEqual(res.status_code, 303)
            self.assertNotIn('attempt=', res['Location'])
        self.assertNotEqual(self.order(data['order_id']).payment_status, 'PAID')

    def test_size_cap_413(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt)
        big = urlencode(dict(f, junk='x' * (views.BACK_MAX_BYTES + 10)))
        res = self.client.post(self.URL, big, content_type='application/x-www-form-urlencoded')
        self.assertEqual(res.status_code, 413)
        self.assertNotEqual(self.order(data['order_id']).payment_status, 'PAID')
        res = self.client.generic('POST', self.URL, 'x' * (views.BACK_MAX_BYTES + 1), content_type='')
        self.assertEqual(res.status_code, 413)

    def test_body_at_the_cap_is_still_read(self):
        res = self.client.generic('POST', self.URL, 'a=' + 'x' * (views.BACK_MAX_BYTES - 2),
                                  content_type='application/x-www-form-urlencoded')
        self.assertEqual(res.status_code, 303)

    def test_get_is_still_refused(self):
        self.assertEqual(self.client.get(self.URL).status_code, 405)

    def test_disabled_without_credentials(self):
        with override_settings(OCEANPAYMENT_SECURE_CODE_CARD=''):
            self.assertEqual(self.client.post(self.URL, {'a': 'b'}).status_code, 503)

    def test_raw_body_is_logged_sanitised_before_verification(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, payment_id='PB4')
        f['signValue'] = 'ABCDEF0123456789' * 4              # forged: verification fails
        extra = dict(f, SecureCode='TOPSECRET-VALUE', card_number='4111111111111111',
                     password='hunter2-pass', cvv='123')
        for body, ctype in ((urlencode(extra), 'application/x-www-form-urlencoded'),
                            (json.dumps(extra), 'application/json')):
            with self.assertLogs('Order.oceanpayment.views', level='INFO') as logs:
                res = self.client.post(self.URL, body, content_type=ctype)
            text = '\n'.join(logs.output)
            self.assertEqual(res.status_code, 303)
            self.assertIn('order_number', text)                # the raw shape is there ...
            self.assertIn(attempt.merchant_ref, text)
            for secret in (f['signValue'], 'TOPSECRET-VALUE', '4111111111111111', 'hunter2-pass',
                           SECRET, '123&', 'ABCDEF0123456789'):
                self.assertNotIn(secret, text)                 # ... the secrets are not
            self.assertRegex(text, r'signValue=\*\*\*')

    def test_multipart_body_log_masks_the_signature_too(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt)
        with self.assertLogs('Order.oceanpayment.views', level='INFO') as logs:
            self.client.post(self.URL, f)
        self.assertNotIn(f['signValue'], '\n'.join(logs.output))

    def test_sanitiser_unit(self):
        text = views.sanitize_raw_body(
            'account=100001&signValue=AAAA&secure_code=zz&terminal=1&x={"key":"k1","Password": "pw"}'
            '&n=4111 1111 1111 1111&when=2026-12-18 10:00:00&payment_status=1')
        for gone in ('AAAA', 'zz', 'k1', 'pw', '4111', '100001', '2026-12-18'):
            self.assertNotIn(gone, text)
        self.assertIn('payment_status=1', text)
        self.assertIn('signValue=***', text)
        self.assertIn('ELW-20261222-482719-AB12CD',
                      views.sanitize_raw_body('order_number=ELW-20261222-482719-AB12CD'))
        self.assertNotIn('4111', views.sanitize_raw_body('c=4111-1111-1111-1111&d=4111111111111111'))
        self.assertLessEqual(len(views.sanitize_raw_body('a=' + 'a' * 100000)),
                             views.BACK_LOG_CHARS + 20)


class BackLogAllowlistTests(SimpleTestCase):
    """P1-1: the body is parsed first; only allowlisted fields keep their value."""
    CARD = '4111111111111111'

    def san(self, raw, ctype='application/x-www-form-urlencoded'):
        return views.sanitize_raw_body(raw, ctype)

    def assertClean(self, text, *secrets):
        for secret in secrets or (self.CARD, '4111', '1111', 'hunter2', 'TOPSECRET'):
            self.assertNotIn(secret, text)

    def test_percent_encoded_sensitive_names(self):
        text = self.san('%73ecure%43ode=TOPSECRET&card%5Fnumber=4111111111111111'
                        '&sign%56alue=ABCD&payment_status=1')
        self.assertClean(text, 'TOPSECRET', self.CARD, 'ABCD')
        self.assertIn('payment_status=1', text)
        self.assertIn('<field>=***', text)

    def test_unicode_escaped_json_keys(self):
        body = '{"\\u0073ecureCode":"TOPSECRET","c\\u0061rd":"4111 1111 1111 1111","payment_status":"1"}'
        text = self.san(body, 'application/json')
        self.assertClean(text)
        self.assertNotIn('secureCode', text)
        self.assertIn('payment_status=1', text)

    def test_alternative_card_and_cvv_names(self):
        text = self.san('pan=4111111111111111&cc_num=4111111111111111&cardNum=4111111111111111'
                        '&cvv2=123&cvc=456&card_security=789&securityCode=321&order_currency=USD&payment_status=1')
        self.assertClean(text, self.CARD, '123', '456', '789', '321')
        self.assertIn('order_currency=USD', text)

    def test_spaced_and_odd_card_numbers_in_allowlisted_values(self):
        for odd in ('4111 1111 1111 1111', '4111-1111-1111-1111', '41111111 11111111',
                    '4111 111111 111111', '411111111111111111111', '4111  1111'):
            text = self.san(urlencode({'payment_details': odd, 'order_number': odd,
                                       'payment_id': odd, 'x': odd}))
            if odd == '4111  1111':
                continue                      # < 12 digits: nothing to mask, nothing secret
            self.assertNotIn('4111', text, odd)
            self.assertNotIn('1111', text, odd)

    def test_order_reference_survives_but_other_digits_do_not(self):
        text = self.san('order_number=ELW-20261222-482719-AB12CD&payment_id=1234567890123456')
        self.assertIn('ELW-20261222-482719-AB12CD', text)
        self.assertNotIn('1234567890123456', text)       # card-number-shaped id is masked
        self.assertIn('payment_id=***', text)

    def test_unknown_fields_are_names_only(self):
        text = self.san('foo=bar&secret_thing=zzz&payment_status=1')
        self.assertIn('<field>=***', text)
        self.assertNotIn('foo', text)
        self.assertNotIn('bar', text)
        self.assertNotIn('zzz', text)

    def test_malformed_bodies_log_metadata_only(self):
        for raw, ctype in ((b'4111111111111111', 'text/plain'),
                           (b'4111 1111 1111 1111 cvv 123', 'application/x-www-form-urlencoded'),
                           (b'{"card": "4111111111111111"', 'application/json'),
                           (b'\xff\xfe4111111111111111', ''),
                           (b'--x\r\ncontent-disposition: form-data; name="pan"\r\n\r\n4111111111111111',
                            'multipart/form-data; boundary=BROKEN'),
                           (b'', 'application/json')):
            text = self.san(raw, ctype)
            self.assertClean(text)
            self.assertIn('bytes', text)

    def test_digit_data_in_a_field_name_is_not_logged(self):
        text = self.san('4111111111111111=1&4111-1111-1111-1111=2')
        self.assertClean(text)

    def test_nested_json_values_are_not_logged(self):
        text = self.san('{"payment_status":"1","card":{"pan":"4111111111111111"}}',
                        'application/json')
        self.assertClean(text)
        self.assertIn('payment_status=1', text)

    def test_multipart_body(self):
        boundary = 'BOUND'
        parts = ''.join('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                        % (boundary, k, v) for k, v in (
                            ('payment_status', '1'), ('signValue', 'ABCD'),
                            ('card_no', '4111 1111 1111 1111'), ('password', 'hunter2'),
                            ('order_currency', 'USD'))) + '--%s--\r\n' % boundary
        text = self.san(parts.encode(), 'multipart/form-data; boundary=%s' % boundary)
        self.assertClean(text, 'ABCD', self.CARD, '4111', 'hunter2')
        self.assertIn('payment_status=1', text)
        self.assertIn('order_currency=USD', text)
        self.assertNotIn('card_no', text)             # unknown name: <field>=***

    def test_logged_before_verification_for_encoded_keys(self):
        # the view-level hook uses the same function, with the real content type
        text = self.san('%63vv=123&payment_status=1')
        self.assertNotIn('123', text)


# ── 5. no manual / immediate release ──────────────────────────────────────────

def _routes(patterns, prefix=''):
    for p in patterns:
        if isinstance(p, URLResolver):
            yield from _routes(p.url_patterns, prefix + str(p.pattern))
        elif isinstance(p, URLPattern):
            yield prefix + str(p.pattern)


@override_settings(**FAKE)
class NoImmediateRelease(OceanBase):
    def test_service_has_no_manual_release(self):
        self.assertFalse(hasattr(service, 'manual_release'))

    def test_admin_offers_no_release_action_even_to_superusers(self):
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.create_superuser('root-op@example.test', 'x-pw-123')
        request = RequestFactory().get('/admin/')
        request.user = user
        model_admin = admin.site._registry[Attempt]
        self.assertFalse([a for a in model_admin.get_actions(request) if 'release' in a])
        self.assertFalse(model_admin.has_delete_permission(request))

    def test_no_release_route_exists(self):
        self.assertFalse([r for r in _routes(get_resolver().url_patterns)
                          if 'release' in r.lower() and 'oceanpayment' in r.lower()])

    def test_pending_attempt_is_only_cleared_by_reconcile_rules(self):
        """An evidence-free READY attempt that Oceanpayment does not know stays protected when
        auto-release is off (the default): the not-found answers only alert."""
        data, attempt, _ = self.prepared()
        Attempt.objects.filter(pk=attempt.pk).update(
            created_at=attempt.created_at.replace(year=2020), not_found_count=1,
            last_not_found_at=attempt.created_at.replace(year=2020))
        outcome = service.apply_query_result(
            attempt.pk, {'account': '100001', 'terminal': attempt.terminal,
                         'order_number': attempt.merchant_ref, 'payment_results': '2'},
            source='reconcile')
        self.assertEqual(outcome, 'release_eligible_manual')
        self.assertEqual(self.reload(attempt).state, Attempt.READY)
        self.assertIn('stays open', mail.outbox[-1].subject)
        self.assertNotIn('admin', mail.outbox[-1].body.lower().replace('administrator', ''))
