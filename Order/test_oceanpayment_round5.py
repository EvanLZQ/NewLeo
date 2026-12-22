"""Oceanpayment round 5 (backend): conflicting signed evidence survives to settlement (P1-2 /
P2-6), strict two-letter states (P1-3), sanctions on the canonicalised state (P1-4)."""
from django.core import mail
from django.test import SimpleTestCase, override_settings

from Order.models import OceanPaymentAttempt as Attempt
from Order.oceanpayment import billing, client, service
from Order.test_oceanpayment import API, FAKE, OceanBase


def alerts():
    return [m for m in mail.outbox if 'Oceanpayment' in m.subject]


@override_settings(**FAKE)
class ConflictingEvidenceBase(OceanBase):
    def pid(self, attempt):
        return 'PAYC' + attempt.merchant_ref[-12:].replace('-', '')

    def clean_answer(self, attempt):
        f = self.fields(attempt, payment_id=self.pid(attempt), payment_amount='')
        return self.answer_from(f)

    def offline(self, attempt):
        """Oceanpayment's status endpoint is unreachable while the signed message arrives."""
        self.server[attempt.merchant_ref] = client.QueryError('down')

    def back(self, f):
        return self.client.post(API + 'back', f)

    def assertParked(self, data, attempt):
        order = self.order(data['order_id'])
        self.assertNotEqual(order.payment_status, 'PAID')
        self.assertNotEqual(self.reload(attempt).state, Attempt.SUCCEEDED)

    def assertPaidThenFlagged(self, data, attempt):
        order = self.order(data['order_id'])
        self.assertEqual(order.payment_status, 'PAID')       # the payment itself is untouched
        self.assertTrue(order.needs_review)


class NoticeVersusQuery(ConflictingEvidenceBase):
    CONFLICTS = (dict(order_currency='EUR'), dict(order_currency='CAD'),
                 dict(order_amount='1.00'), dict(order_currency=''))

    def test_conflicting_notice_then_clean_query_never_auto_settles(self):
        for conflict in self.CONFLICTS:
            data, attempt, _ = self.prepared()
            self.offline(attempt)
            self.send_notice(attempt, payment_id=self.pid(attempt), payment_amount='', **conflict)
            outcome = service.apply_query_result(attempt.pk, self.clean_answer(attempt),
                                                 source='reconcile')
            self.assertNotEqual(outcome, 'paid', conflict)
            self.assertParked(data, attempt)
            self.assertEqual(self.reload(attempt).state, Attempt.REVIEW, conflict)
            mail.outbox = []

    def test_clean_query_then_conflicting_notice_flags_the_paid_order(self):
        for conflict in self.CONFLICTS:
            data, attempt, _ = self.prepared()
            self.assertEqual(service.apply_query_result(
                attempt.pk, self.clean_answer(attempt)), 'paid')
            self.send_notice(attempt, payment_id=self.pid(attempt), payment_amount='', **conflict)
            self.assertPaidThenFlagged(data, attempt)
            mail.outbox = []

    def test_without_payment_amount_a_non_usd_notice_is_still_caught(self):
        data, attempt, _ = self.prepared()
        f = self.fields(attempt, payment_id=self.pid(attempt), order_currency='EUR')
        f.pop('payment_amount')          # not signed: simply absent
        self.offline(attempt)
        self.notice(f)
        self.assertNotEqual(service.apply_query_result(
            attempt.pk, self.clean_answer(attempt)), 'paid')

    def test_clean_notice_and_clean_query_still_pay(self):
        data, attempt, _ = self.prepared()
        self.send_notice(attempt, payment_amount='')
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')


class BackVersusQuery(ConflictingEvidenceBase):
    def test_conflicting_back_is_recorded_as_evidence(self):
        data, attempt, _ = self.prepared()
        res = self.back(self.fields(attempt, order_currency='EUR', payment_id=self.pid(attempt)))
        self.assertEqual(res.status_code, 303)
        self.assertNotIn('attempt=', res['Location'])
        event = attempt.events.get(source='back')
        self.assertTrue(event.verified)
        self.assertEqual(event.payload['order_currency'], 'EUR')

    def test_conflicting_back_then_clean_query_never_auto_settles(self):
        for conflict in (dict(order_currency='EUR'), dict(order_amount='1.00')):
            data, attempt, _ = self.prepared()
            self.back(self.fields(attempt, payment_id=self.pid(attempt), payment_amount='', **conflict))
            outcome = service.apply_query_result(attempt.pk, self.clean_answer(attempt),
                                                 source='reconcile')
            self.assertNotEqual(outcome, 'paid', conflict)
            self.assertParked(data, attempt)
            mail.outbox = []

    def test_clean_query_then_conflicting_back_flags_the_paid_order(self):
        for conflict in (dict(order_currency='EUR'), dict(order_amount='1.00')):
            data, attempt, _ = self.prepared()
            self.assertEqual(service.apply_query_result(
                attempt.pk, self.clean_answer(attempt)), 'paid')
            self.back(self.fields(attempt, payment_id=self.pid(attempt), payment_amount='', **conflict))
            self.assertPaidThenFlagged(data, attempt)
            mail.outbox = []


class PresentPaymentAmountOnBack(ConflictingEvidenceBase):
    """P2-6: a PRESENT, mismatching payment_amount on a browser return counts like on a notice."""

    def test_back_then_clean_query_is_parked(self):
        for value in ('1.00', 'abc', '0.00'):
            data, attempt, _ = self.prepared()
            self.back(self.fields(attempt, payment_id=self.pid(attempt), payment_amount=value))
            self.assertParked(data, attempt)
            mail.outbox = []

    def test_clean_query_then_back_is_flagged(self):
        data, attempt, _ = self.prepared()
        self.assertEqual(service.apply_query_result(attempt.pk, self.clean_answer(attempt)),
                         'paid')
        self.back(self.fields(attempt, payment_id=self.pid(attempt), payment_amount='1.00'))
        self.assertPaidThenFlagged(data, attempt)

    def test_absent_or_null_payment_amount_on_back_still_pays(self):
        for value in ('', 'null', None):
            data, attempt, _ = self.prepared()
            f = self.fields(attempt, payment_id=self.pid(attempt), payment_amount=value or '')
            if value is None:
                f.pop('payment_amount')
            self.back(f)
            self.assertEqual(self.order(data['order_id']).payment_status, 'PAID', value)
            mail.outbox = []

    def test_matching_payment_amount_on_back_pays(self):
        data, attempt, _ = self.prepared()
        self.back(self.fields(attempt, payment_id=self.pid(attempt)))
        self.assertEqual(self.order(data['order_id']).payment_status, 'PAID')


# ── P1-3: exactly two ASCII letters ───────────────────────────────────────────

class StrictStates(SimpleTestCase):
    def test_other_countries_need_exactly_two_letters(self):
        for country, raw, want in (('GB', 'ab', 'AB'), ('DE', 'BY', 'BY'), ('MX', 'Jalisco (JA)', 'JA'),
                                   ('FR', ' idf ', ''), ('BR', 'Sao Paulo (SP)', 'SP'),
                                   ('IT', 'Roma (rm)', 'RM')):
            self.assertEqual(billing.resolve_state(country, raw), want, (country, raw))

    def test_everything_else_is_refused(self):
        for raw in ('A', '1', '12', '123', 'ABC', 'A1', '1A', 'Greater London', 'Bayern',
                    'Name (X)', 'Name (123)', 'Name (ABC)', 'Name (A1)', 'Name (4)', '(AB',
                    'AB)', 'A B', 'A-B', 'ÄÖ¿', '', '  '):
            self.assertEqual(billing.resolve_state('DE', raw), '', raw)

    def test_non_ascii_letters_are_not_two_letters(self):
        self.assertEqual(billing.resolve_state('DE', 'ÄÖ'), 'AO')      # transliterated first
        self.assertEqual(billing.resolve_state('DE', '北京'), '')
        self.assertEqual(billing.resolve_state('DE', 'Ｂｙ'), 'BY')       # NFKD -> ASCII

    def test_us_and_ca_accept_only_their_own_codes(self):
        self.assertEqual(billing.resolve_state('US', 'ny'), 'NY')
        self.assertEqual(billing.resolve_state('US', 'New York (NY)'), 'NY')
        self.assertEqual(billing.resolve_state('CA', 'Ontario (ON)'), 'ON')
        for country, raw in (('US', 'ON'), ('CA', 'NY'), ('US', 'ZZ'), ('CA', 'Foo (ZZ)'),
                             ('US', 'Foo (ON)'), ('US', 'NYC'), ('CA', 'ONT')):
            self.assertEqual(billing.resolve_state(country, raw), '', (country, raw))

    def test_australia_keeps_its_three_letter_codes_unchanged(self):
        # OPEN QUESTION for Oceanpayment: AU ISO 3166-2 codes have 3 letters, no 2-letter form
        # is invented. Behaviour documented here, not endorsed.
        self.assertEqual(billing.resolve_state('AU', 'NSW'), 'NSW')
        self.assertEqual(billing.resolve_state('AU', 'New South Wales (NSW)'), 'NSW')
        self.assertEqual(billing.resolve_state('AU', 'Victoria'), 'VIC')
        self.assertEqual(billing.resolve_state('AU', 'WA'), 'WA')
        self.assertEqual(billing.resolve_state('AU', 'XX'), '')
        self.assertEqual(billing.resolve_state('AU', 'Foo (NY)'), '')


@override_settings(**FAKE)
class StrictStatesAtPrepare(OceanBase):
    def go(self, **billing_):
        data = self.pending()
        _k, res = self.prepare(data['order_id'], billing=dict(
            {'country': 'DE', 'state': 'BY', 'city': 'Berlin', 'address': '1 Main St'}, **billing_))
        return res

    def test_bad_states_are_400_state_unresolved_and_create_no_attempt(self):
        for raw in ('B', 'BAY', '12', 'Bayern', 'Name (123)', 'Name (X)'):
            res = self.go(state=raw)
            self.assertEqual(res.status_code, 400, raw)
            self.assertEqual(res.data['code'], 'billing_state_unresolved', raw)
            self.assertEqual(res.data['fields'], ['state'], raw)
        self.assertEqual(Attempt.objects.count(), 0)

    def test_two_letters_are_sent_upper_case(self):
        res = self.go(state='by')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['params']['billing_state'], 'BY')

    def test_australian_label_from_the_storefront_is_sent_as_the_iso_code(self):
        res = self.go(country='AU', state='New South Wales (NSW)')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['params']['billing_state'], 'NSW')


# ── P1-4: sanctions after canonicalisation ────────────────────────────────────

class SanctionsAfterCanonicalisation(SimpleTestCase):
    def blocked(self, country, state, texts=()):
        with self.assertRaises(billing.BillingError, msg=(country, state)) as cm:
            billing.check_sanctions(country, state, list(texts),
                                    state_code=billing.resolve_state(country, state))
        self.assertEqual(cm.exception.code, billing.REGION_SANCTIONED, (country, state))

    def test_parenthesised_sanctioned_code_is_caught(self):
        for state in ('Something (43)', 'Krym (UA-43)', 'x (40)', 'x (14)', 'x(09)', 'x ( 23 )',
                      'x (65)', 'UA-43', 'ua-43', ' 43 ', 'UA - 43', '(43)', 'Foo (ua-40)'):
            self.blocked('UA', state)

    def test_all_gaza_strip_governorates_by_iso_code(self):
        for code in ('GZA', 'NGZ', 'DEB', 'KYS', 'RFH', 'GZ', 'PS-GZA', 'PS-NGZ', 'PS-DEB',
                     'PS-KYS', 'PS-RFH', 'gza', 'ps-rfh', 'Rafah (RFH)', 'Anything (NGZ)',
                     'x (PS-DEB)'):
            self.blocked('PS', code)

    def test_gaza_strip_governorates_by_name(self):
        for text in ('Rafah', 'Khan Yunis', 'Khan Younis', 'Deir al-Balah', 'Deir el Balah',
                     'North Gaza', 'Gaza City'):
            self.blocked('PS', 'XX', [('city', text)])
            self.blocked('PS', text)

    def test_west_bank_governorates_are_not_blocked(self):
        for code in ('BTH', 'HBN', 'JEN', 'JRH', 'JEM', 'NBS', 'QQA', 'RBH', 'SLT', 'TBS', 'TKM'):
            billing.check_sanctions('PS', code, [('city', 'Ramallah')],
                                    state_code=billing.resolve_state('PS', code))

    def test_the_codes_only_apply_to_their_own_country(self):
        for country, state in (('US', 'NY'), ('DE', 'BY'), ('GB', 'AB')):
            billing.check_sanctions(country, state, [], state_code=state)
        billing.check_sanctions('DE', '43', [], state_code='')
        billing.check_sanctions('US', 'RFH', [], state_code='')
        billing.check_sanctions('US', 'NY', [('city', 'Rafah')])        # city name only blocks in PS / IL

    def test_ordinary_ukrainian_and_palestinian_states_pass(self):
        billing.check_sanctions('UA', 'KV', [('city', 'Kyiv')], state_code='KV')
        billing.check_sanctions('UA', 'Lviv (46)', [], state_code='')
        billing.check_sanctions('PS', 'JEN', [], state_code='JEN')


@override_settings(**FAKE)
class SanctionsAtPrepare(OceanBase):
    def go(self, **billing_):
        data = self.pending()
        _k, res = self.prepare(data['order_id'], billing=dict(
            {'country': 'UA', 'state': 'KV', 'city': 'Kyiv', 'address': '1 Main St'}, **billing_))
        return res

    def test_labelled_sanctioned_code_gets_the_sanctions_message_not_unresolved(self):
        for country, state in (('UA', 'Something (43)'), ('UA', 'UA-43'), ('PS', 'Rafah (RFH)'),
                               ('PS', 'KYS'), ('PS', 'North Gaza (NGZ)'), ('PS', 'DEB')):
            res = self.go(country=country, state=state)
            self.assertEqual(res.status_code, 400, (country, state))
            self.assertEqual(res.data['code'], 'billing_region_sanctioned', (country, state))
            self.assertEqual(res.data['fields'], ['state'])
        self.assertEqual(Attempt.objects.count(), 0)

    def test_ordinary_ukrainian_address_still_works(self):
        res = self.go()
        self.assertEqual(res.status_code, 200, res.content)
