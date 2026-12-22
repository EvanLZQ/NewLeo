"""Oceanpayment follow-up fixes: strict back-body logging, Gaza / regional sanctions scoping,
RecursionError-proof JSON handling. FAKE credentials only."""
import json
from urllib.parse import urlencode

from django.test import SimpleTestCase, override_settings

from Order.oceanpayment import billing, views
from Order.test_oceanpayment import API, FAKE, OceanBase

CARD = '4111111111111111'


def san(raw, ctype='application/x-www-form-urlencoded'):
    return views.sanitize_raw_body(raw, ctype)


class StrictBackLogging(SimpleTestCase):
    def test_payment_details_is_never_logged(self):
        text = san(urlencode({'payment_status': '1', 'payment_details': 'CODE: 99 card 4111'}))
        self.assertIn('payment_details=***', text)
        self.assertNotIn('CODE', text)
        self.assertNotIn('4111', text)

    def test_sensitive_text_inside_methods_and_other_tokens(self):
        for name in ('methods', 'card_type', 'card_scheme', 'notice_type', 'response_type',
                     'payment_authtype'):
            for bad in ('my password is hunter2-secret', 'Credit 4111 1111 1111 1111',
                        'x' * 33, 'a=b&c=d', 'visa<script>', 'one two three'):
                text = san(urlencode({'payment_status': '1', name: bad}))
                self.assertIn('%s=***' % views._KNOWN_FIELDS[name.lower()], text, (name, bad))
                self.assertNotIn('hunter2', text)
                self.assertNotIn('4111', text)
        text = san(urlencode({'payment_status': '1', 'methods': 'Credit Card', 'card_type': 'Visa'}))
        self.assertIn('methods=Credit Card', text)
        self.assertIn('card_type=Visa', text)

    def test_field_formats(self):
        ok = {'order_number': 'ELW-20261222-482719', 'payment_id': 'PB4abc12',
              'payment_status': '1', 'order_currency': 'USD', 'order_amount': '92.12',
              'payment_country': 'US'}
        text = san(urlencode(ok))
        for k, v in ok.items():
            self.assertIn('%s=%s' % (k, v), text)
        bad = {'order_number': 'hello world', 'payment_id': 'a b', 'payment_status': '1 or 1=1',
               'order_currency': 'US1', 'order_amount': '12,5 x', 'payment_country': 'United States'}
        text = san(urlencode(dict(bad, signValue='x')))
        for k in bad:
            self.assertIn('%s=***' % k, text)

    def test_card_like_values_in_odd_formats(self):
        for odd in ('4111 1111 1111 1111', '4111-1111-1111-1111', '4111.1111.1111.1111',
                    '4111_1111_1111_1111', '４１１１１１１１１１１１１１１１', CARD, '4111111111111111111111',
                    '4111 1111 11111111', '4111%201111%201111%201111', 'ELW-4111111111111111'):
            fields = {k: odd for k in ('order_number', 'payment_id', 'payment_status',
                                       'order_currency', 'order_amount', 'payment_country',
                                       'methods', 'card_type', 'card_scheme', 'notice_type',
                                       'response_type', 'payment_authtype', 'payment_details')}
            text = san(urlencode(fields))
            self.assertNotIn('4111', text, odd)
            self.assertNotIn('1111', text, odd)

    def test_card_number_used_as_field_name(self):
        text = san(urlencode({CARD: 'x', '4111 1111 1111 1111': 'y', 'payment_status': '1'}))
        self.assertNotIn('4111', text)
        self.assertNotIn('1111', text)
        self.assertEqual(text.count('<field>=***'), 2)

    def test_unknown_names_are_not_logged(self):
        text = san('payment_status=1&my_secret_name=v&password=p')
        self.assertNotIn('my_secret_name', text)
        self.assertNotIn('password', text)
        self.assertEqual(text.count('<field>=***'), 2)

    def test_known_sensitive_names_logged_masked(self):
        text = san('payment_status=1&card_number=%s&signValue=AB&cvv=123' % CARD)
        for want in ('card_number=***', 'signValue=***', 'cvv=***'):
            self.assertIn(want, text)
        self.assertNotIn('123', text)

    def test_unrecognised_bodies_are_metadata_only(self):
        for raw, ctype in ((b'{"card": "4111111111111111", "x": "a=b"', 'application/json'),
                           (b'{"a": "b=c', 'application/json'),
                           (b'foo=bar&card=4111111111111111', 'application/x-www-form-urlencoded'),
                           (b'order_currency=USD&methods=Credit', 'application/x-www-form-urlencoded'),
                           (b'garbage = 4111111111111111', 'text/plain')):
            text = san(raw, ctype)
            self.assertTrue(text.startswith('[unparsed/unrecognised, %d bytes' % len(raw)), text)
            self.assertNotIn('4111', text)
            self.assertNotIn('foo', text)
            self.assertNotIn('methods', text)

    def test_deeply_nested_json_in_logging(self):
        raw = ('[' * 200000 + ']' * 200000).encode()
        text = san(raw, 'application/json')
        self.assertIn('unparsed/unrecognised', text)
        raw = ('{"a":' * 100000 + '1' + '}' * 100000).encode()
        self.assertIn('unparsed/unrecognised', san(raw, 'application/json'))

    def test_deeply_nested_json_does_not_break_parsing(self):
        raw = ('{"a":' * 5000 + '1' + '}' * 5000).encode()
        self.assertEqual(views.parse_back_body(raw, 'application/json'), {})
        self.assertEqual(views.parse_back_body(b'[' * 100000, 'application/json'), {})
        self.assertEqual(views.parse_back_body(b'[' * 100000, 'text/plain'), {})


@override_settings(**FAKE)
class DeepJsonBackEndpoint(OceanBase):
    URL = API + 'back'

    def test_nested_json_follows_the_normal_redirect_path(self):
        for body in ('[' * 8000, '{"a":' * 2000 + '1' + '}' * 2000, '{"payment_status":' * 900):
            for ctype in ('application/json', 'text/plain', ''):
                res = self.client.generic('POST', self.URL, body, content_type=ctype)
                self.assertEqual(res.status_code, 303, (ctype, body[:10]))
                self.assertNotIn('attempt=', res['Location'])


# ── sanctions ─────────────────────────────────────────────────────────────────

class GazaNameVariants(SimpleTestCase):
    NAMES = ('Gaza', 'Gaza City', 'North Gaza', 'North-Gaza', 'NorthGaza', 'north  gaza',
             'Khan Yunis', 'Khan-Yunis', 'KhanYunis', 'Khan Younis', 'Khan-Younis', 'Khan Yunus',
             'Khan - Yunis', 'Khan Yonis', 'Deir al-Balah', 'Deir-al-Balah', 'Deir al Balah',
             'Deir el-Balah', 'Deir-el-Balah', 'Deiralbalah', 'Deir albalah', 'Dair al-Balah',
             'Dair-el-Balah', 'Rafah', 'Rafah-City', '12 Main St, Khan-Yunis')

    def blocked(self, country, state, texts):
        with self.assertRaises(billing.BillingError, msg=(country, state, texts)) as cm:
            billing.check_sanctions(country, state, texts)
        self.assertEqual(cm.exception.code, billing.REGION_SANCTIONED)

    def test_every_variant_blocked_for_ps_and_il_in_city_and_address(self):
        for country in ('PS', 'IL'):
            for name in self.NAMES:
                self.blocked(country, 'XX', [('city', name)])
                self.blocked(country, 'XX', [('address', name)])

    def test_state_field_blocks_every_variant_in_any_country(self):
        for country in ('PS', 'IL', 'US', 'DE', ''):
            for name in self.NAMES:
                self.blocked(country, name, [])

    def test_gaza_names_in_city_do_not_block_unrelated_countries(self):
        for country in ('US', 'CA', 'GB', 'DE', 'JO', 'EG'):
            billing.check_sanctions(country, 'XX', [('city', 'Rafah'), ('address', '5 Gaza Road, Khan-Yunis')])

    def test_ordinary_ps_il_addresses_allowed(self):
        for country in ('PS', 'IL'):
            billing.check_sanctions(country, 'XX', [
                ('city', 'Ramallah'), ('address', '1 Jaffa Street, Tel Aviv'),
                ('address', 'Hebron Road 12'), ('city', 'Nablus'), ('city', 'Jerusalem'),
                ('city', 'Khanyon'), ('address', 'Rafahim Street 3')])


class RegionScoping(SimpleTestCase):
    def test_unrelated_country_street_names_allowed(self):
        for country in ('US', 'CA', 'GB', 'DE'):
            billing.check_sanctions(country, 'XX', [
                ('address', '12 Crimea Avenue'), ('city', 'Kherson'), ('address', '3 Donetsk Rd'),
                ('address', '9 Kosovo Street'), ('address', '1 Sevastopol Way'),
                ('city', 'Lugansk'), ('address', 'Zaporozhye Ln'), ('address', 'Gaza Blvd')])

    def test_ordinary_ua_ps_addresses_allowed(self):
        billing.check_sanctions('UA', 'KV', [('city', 'Kyiv'), ('address', '1 Khreshchatyk St'),
                                             ('city', 'Lviv'), ('address', '2 Kosovo Lane')])
        billing.check_sanctions('PS', 'JEN', [('city', 'Jenin'), ('address', '5 Crimea Ave')])

    def test_ukrainian_regions_blocked_for_ua_and_ru_city_address(self):
        for country in ('UA',):
            for text in ('Crimea', 'Krym', 'Sevastopol', 'Donetsk', 'Luhansk', 'Zaporizhzhia',
                         'Kherson', '1 Lenina, Simferopol, CRIMEA'):
                with self.assertRaises(billing.BillingError, msg=(country, text)):
                    billing.check_sanctions('UA', 'KY', [('city', text)])

    def test_ru_is_a_sanctioned_country_anyway(self):
        with self.assertRaises(billing.BillingError):
            billing.check_sanctions('RU', '', [('city', 'Crimea')])

    def test_kosovo_scope(self):
        for country in ('RS', ''):
            with self.assertRaises(billing.BillingError, msg=country):
                billing.check_sanctions(country, 'XX', [('city', 'Pristina, Kosovo')])
        with self.assertRaises(billing.BillingError):
            billing.check_sanctions('XK', '', [])

    def test_state_field_blocks_every_region_regardless_of_country(self):
        for country in ('US', 'CA', 'DE', 'UA', 'PS'):
            for state in ('Crimea', 'Sevastopol', 'Donetsk', 'Luhansk', 'Zaporizhzhia', 'Kherson',
                          'Kosovo', 'Gaza', 'Khan-Yunis'):
                with self.assertRaises(billing.BillingError, msg=(country, state)):
                    billing.check_sanctions(country, state, [])

    def test_subdivision_codes_still_enforced(self):
        for country, state in (('UA', '43'), ('UA', 'UA-14'), ('PS', 'RFH'), ('PS', 'PS-KYS')):
            with self.assertRaises(billing.BillingError):
                billing.check_sanctions(country, state, [], state_code=state)

    def test_scoping_table_mirrors_the_storefront(self):
        hit = billing._region_text_hit
        self.assertTrue(hit('Crimea', 'RU', 'city'))      # RU is refused earlier as a country
        self.assertTrue(hit('Crimea', 'UA', 'address'))
        self.assertFalse(hit('Crimea', 'US', 'address'))
        self.assertTrue(hit('Rafah', 'IL', 'city'))
        self.assertTrue(hit('Rafah', 'PS', 'city'))
        self.assertFalse(hit('Rafah', 'EG', 'city'))
        self.assertTrue(hit('Kosovo', '', 'city'))
        self.assertTrue(hit('Kosovo', 'RS', 'city'))
        self.assertFalse(hit('Kosovo', 'US', 'city'))
        self.assertTrue(hit('Kosovo', 'US', 'state'))
