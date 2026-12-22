"""Oceanpayment round 7: residual diagnostic-log leaks (token fields, payment_id shapes,
malformed / JSON-typed bodies). FAKE data only."""
import json
from urllib.parse import urlencode

from django.test import SimpleTestCase

from Order.oceanpayment import views

FORM = 'application/x-www-form-urlencoded'


def san(raw, ctype=FORM):
    return views.sanitize_raw_body(raw, ctype)


class TokenFieldsSingleWordOnly(SimpleTestCase):
    def test_full_name_in_methods_is_masked(self):
        text = san(urlencode({'payment_status': '1', 'methods': 'Jane Doe'}))
        self.assertIn('methods=***', text)
        self.assertNotIn('Jane', text)

    def test_two_word_tokens_masked_in_every_token_field(self):
        for name in ('notice_type', 'response_type', 'methods', 'card_type', 'card_scheme',
                     'payment_authtype'):
            text = san(urlencode({'payment_status': '1', name: 'John Smith'}))
            self.assertIn('%s=***' % views._KNOWN_FIELDS[name], text)
            self.assertNotIn('John', text)

    def test_known_values_still_logged(self):
        text = san(urlencode({'payment_status': '1', 'methods': 'Credit Card',
                              'card_scheme': 'American Express', 'card_type': 'Visa',
                              'notice_type': 'notice'}))
        for frag in ('methods=Credit Card', 'card_scheme=American Express', 'card_type=Visa',
                     'notice_type=notice'):
            self.assertIn(frag, text)


class PaymentIdShapes(SimpleTestCase):
    def pid(self, value):
        return san(urlencode({'payment_status': '1', 'payment_id': value}))

    def test_letter_prefix_with_card_digits_masked(self):
        text = self.pid('A4111111111111111')
        self.assertIn('payment_id=***', text)
        self.assertNotIn('4111', text)

    def test_long_digit_run_anywhere_masked(self):
        for v in ('ab123456789012cd', 'x1234567890123', '1234567890123456789'):
            self.assertIn('payment_id=***', self.pid(v), v)

    def test_luhn_digits_embedded_in_alnum_masked(self):
        # 79927398713 is Luhn-valid (11 digits), interleaved with letters
        v = 'a7992b7398c713'
        self.assertIn('payment_id=***', self.pid(v))
        self.assertNotIn('7992', self.pid(v))

    def test_ordinary_ids_still_logged(self):
        self.assertIn('payment_id=PB4abc12', self.pid('PB4abc12'))
        self.assertIn('payment_id=PB4abc127', self.pid('PB4abc127'))


class MalformedJsonNoFormFallback(SimpleTestCase):
    def test_malformed_json_with_embedded_pairs_is_metadata_only(self):
        for ctype in (FORM, 'application/json', 'text/plain'):
            text = san('{"x": oops &payment_status=1&methods=Example', ctype)
            self.assertTrue(text.startswith('[unparsed/unrecognised'), (ctype, text))
            self.assertNotIn('Example', text)
            self.assertNotIn('payment_status', text)

    def test_bom_and_whitespace_before_brace(self):
        text = san('﻿ \n[ broken &payment_status=1&methods=Example')
        self.assertTrue(text.startswith('[unparsed/unrecognised'))
        self.assertNotIn('Example', text)

    def test_json_content_type_with_invalid_json(self):
        text = san('payment_status=1&methods=Example', 'application/json; charset=utf-8')
        self.assertTrue(text.startswith('[unparsed/unrecognised'))
        self.assertNotIn('Example', text)

    def test_valid_json_and_plain_form_still_logged(self):
        j = san(json.dumps({'payment_status': '1', 'methods': 'Credit Card'}), 'application/json')
        self.assertIn('methods=Credit Card', j)
        f = san('payment_status=1&methods=Visa')
        self.assertIn('methods=Visa', f)
