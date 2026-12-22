"""Oceanpayment business rules: prepare, webhook notice, browser back, status, query results.

Concurrency: every mutation locks the ``OrderInfo`` row FIRST (select_for_update), then the
attempt row, the same order as begin/attach/settle/cancel in Order.views and Order.payments.
Money is never dropped: a verified success that cannot be settled cleanly is recorded as an
OrderPayment, the order is parked ``needs_review`` and staff are e-mailed.

Logging: attempt id / merchant reference / status codes only. The only body that is logged is
the browser-return (back) one, sanitised in views.py; never the signature, the secure code,
card or billing data.
"""
import hashlib
import json
import logging
import re
import secrets
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from Order import payments
from Order.models import CompleteSet, OceanPaymentAttempt, OceanPaymentEvent, OrderInfo, OrderPayment
from Order.service.order_service import bogo_free_item_ids, normalize_country

from . import billing as billing_rules, config, signatures

logger = logging.getLogger(__name__)

PAYMENT_TYPE = 'ocean_card'            # OrderInfo.payment_type (max_length 20)
GATEWAY = 'ocean_payment'
METHOD = 'credit_card'
ACK = 'receive-ok'
SUCCESS_AUTH_TYPES = ('0', '2')        # Sale; 3D Sale. 1/3 are pre-authorisations.
IDEM_KEY = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
_COUNTRY_ISO = {'United States': 'US', 'Canada': 'CA'}

# Whitelisted, non-secret fields kept on a VERIFIED event. ``card_number`` is only ever kept in
# the masked form (first 6 + *** + last 4); see _mask_card.
EVENT_FIELDS = (
    'notice_type', 'push_dateTime', 'response_type', 'account', 'terminal', 'methods',
    'order_number', 'order_currency', 'order_amount', 'card_number', 'card_type', 'card_country',
    'payment_country', 'payment_id', 'payment_status', 'payment_authType', 'payment_details',
    'payment_solutions', 'payment_risk', 'payment_amount', 'payment_exchangeRate',
    'payment_results', 'auth_status', 'payment_dateTime',
    'refund_status', 'chargeBack_status', 'duplicate_status')
# An UNVERIFIED message (refund / dispute notices are not signature-checked) keeps only this.
UNVERIFIED_FIELDS = ('notice_type', 'push_dateTime', 'order_number', 'order_currency',
                     'order_amount', 'payment_id', 'payment_status')
MAX_UNVERIFIED_EVENTS_PER_ATTEMPT = 20
# The note _park_late_claim writes. reconcile_oceanpayment selects exactly the REVIEW attempts that
# still carry it ("late success waiting for the status query"); any other REVIEW (refund,
# duplicate, amount conflict, ...) overwrites the note and so stays with staff.
LATE_CLAIM_NOTE = 'late success claim on a closed attempt: awaiting status query / staff'
# How long / how often reconcile re-queries such an attempt (defaults of the command's options).
LATE_CLAIM_RECHECK_MINUTES = 30
# A late-success REVIEW attempt that later reports refund / chargeback / duplicate flags or a
# pre-authorisation is moved to a note with this prefix: it leaves the automatic reconcile queue
# (which selects LATE_CLAIM_NOTE only) and a later "ordinary success" can no longer settle it.
LATE_CLAIM_MANUAL_PREFIX = 'late success claim, then '
FINANCIAL_FLAGS = ('refund_status', 'chargeBack_status', 'duplicate_status')
_MASKED_CARD = re.compile(r'^\d{6}\*{1,9}\d{4}$')


class ServiceError(Exception):
    """A request refused with an HTTP status and a stable machine code."""

    def __init__(self, http_status, code, message, **extra):
        super().__init__(message)
        self.http_status, self.code, self.message, self.extra = http_status, code, message, extra

    def body(self):
        body = {'code': self.code, 'error': self.message, 'detail': self.message}
        body.update(self.extra)
        return body


# ── prepare ───────────────────────────────────────────────────────────────────

def _clean(value, limit):
    return signatures.canonical(value)[:limit] if value is not None else ''


def _split_name(full_name):
    parts = signatures.canonical(full_name).split()
    if len(parts) < 2:
        return (parts[0] if parts else ''), ''
    return parts[0], ' '.join(parts[1:])


def resolve_billing(order, billing, client_ip):
    """Billing snapshot (already normalised, the form that is signed AND sent). Missing client
    values fall back to the shipping address / order e-mail ("same as shipping"); nothing is
    invented. Raises ServiceError(400) naming the invalid fields (never their values)."""
    billing = billing if isinstance(billing, dict) else {}
    addr = order.address
    ship_first, ship_last = _split_name(addr.full_name if addr else '')
    ship_country = _COUNTRY_ISO.get(normalize_country(addr.country if addr else ''), '')

    def pick(key, fallback, limit):
        value = _clean(billing.get(key), limit)
        return value if value else _clean(fallback, limit)

    name_given = _clean(billing.get('first_name'), 50) or _clean(billing.get('last_name'), 50)
    raw = {
        'first_name': (_clean(billing.get('first_name'), 50) if name_given else ship_first[:50]),
        'last_name': (_clean(billing.get('last_name'), 50) if name_given else ship_last[:50]),
        'email': pick('email', order.email, 255),
        'country': _clean(billing.get('country'), 60) or ship_country,
        'state': pick('state', addr.province_state if addr else '', 100),
        'city': pick('city', addr.city if addr else '', 500),
        'address': pick('address', addr.address if addr else '', 500),
        'zip': pick('zip', addr.post_code if addr else '', 50),
        'phone': pick('phone', addr.phone if addr else '', 50),
    }
    try:
        snap = _normalise_billing(raw)
    except billing_rules.BillingError as exc:
        raise ServiceError(400, exc.code, exc.message, fields=exc.fields)
    snap['ip'] = _clean(client_ip, 50)
    bad = [k for k in ('first_name', 'last_name') if not snap[k]]
    if not (1 <= len(snap['email']) <= 50):
        bad.append('email')
    if not snap['state']:
        bad.append('state')
    if bad:
        raise ServiceError(400, 'invalid_request',
                           'Please complete the billing details (%s).' % ', '.join(bad),
                           fields=bad)
    return snap


def _normalise_billing(raw):
    """Oceanpayment's billing rules (billing.py): sanctioned countries / regions are refused,
    accented Latin is transliterated, anything still non-ASCII is refused, country and state
    become ISO short codes. Order matters: a sanctioned address gets the sanctions message even
    if it is also written in a non-Latin script. Raises billing_rules.BillingError."""
    country_text = billing_rules.transliterate(raw['country']).strip()
    country = billing_rules.resolve_country(country_text) if country_text else ''
    if not country:
        raise billing_rules.BillingError(
            billing_rules.COUNTRY_INVALID, 'Please choose a valid billing country.', ['country'])
    ascii_text = {k: billing_rules.transliterate(raw[k]) for k in
                  ('first_name', 'last_name', 'state', 'city', 'address', 'zip')}
    state = billing_rules.resolve_state(country, ascii_text['state']) if ascii_text['state'] else ''
    billing_rules.check_sanctions(country, ascii_text['state'], [
        ('state', ascii_text['state']), ('city', ascii_text['city']),
        ('address', ascii_text['address'])], state_code=state)
    problems = [k for k, v in ascii_text.items() if billing_rules.non_ascii(v)]
    if billing_rules.non_ascii(raw['email']):
        problems.append('email')
    if raw['phone'] and billing_rules.non_ascii(billing_rules.transliterate(raw['phone'])):
        problems.append('phone')
    if problems:
        raise billing_rules.BillingError(
            billing_rules.UNSUPPORTED_CHARACTERS,
            'Please use Latin letters (A-Z) only for your billing details; accented letters are '
            'converted automatically, other alphabets are not supported (%s).'
            % ', '.join(problems), problems)
    if ascii_text['state']:
        if not state:
            raise billing_rules.BillingError(
                billing_rules.STATE_UNRESOLVED,
                'Please choose your billing state / province from the list (a 2-letter code is '
                'required).', ['state'])
    snap = {k: _clean(ascii_text[k], limit) for k, limit in (
        ('first_name', 50), ('last_name', 50), ('city', 500), ('address', 500), ('zip', 50))}
    snap.update(email=raw['email'], phone=_clean(billing_rules.transliterate(raw['phone']), 50),
                country=country, state=state)
    return snap


def _products(order):
    """The four aligned, comma-separated product fields Oceanpayment requires (settlement
    compliance), from the order's real items. Capped at 500 characters each."""
    names, nums, skus, prices = [], [], [], []
    for cs in CompleteSet.objects.filter(order=order).select_related('frame', 'frame__product'):
        frame = cs.frame
        name = (getattr(getattr(frame, 'product', None), 'name', '') or 'Eyewear')
        row = (_clean(name, 100).replace(',', ' ') or 'Eyewear',
               '1',
               _clean(getattr(frame, 'sku', ''), 40).replace(',', ' ') or 'SKU',
               str(Decimal(str(cs.sub_total or 0)).quantize(Decimal('0.01'))))
        if any(len(','.join(col + [v])) > 500 for col, v in zip((names, nums, skus, prices), row)):
            break
        for col, v in zip((names, nums, skus, prices), row):
            col.append(v)
    if not names:
        names, nums, skus, prices = ['Eyewear'], ['1'], ['ORDER'], [str(
            payments.expected_amount(order.total_amount))]
    return {'productName': ','.join(names), 'productNum': ','.join(nums),
            'productSku': ','.join(skus), 'productPrice': ','.join(prices)}


def build_params(attempt):
    """The signed form fields for ``Oceanpayment.checkout()``, rebuilt deterministically from
    the persisted attempt (same attempt -> byte-identical fields and signature). The secure code
    only goes into the hash; it is never part of the result."""
    if attempt.currency != USD:      # hard USD lock: never sign / send another currency
        raise ServiceError(409, 'currency_not_supported',
                           'Card payments are only available in USD.')
    snap = attempt.billing_snapshot
    params = {
        'account': config.account(),
        'terminal': attempt.terminal,
        'key': settings.OCEANPAYMENT_PUBLIC_KEY,
        'order_number': attempt.merchant_ref,
        'order_currency': attempt.currency,
        'order_amount': '%.2f' % attempt.expected_amount,
        'backUrl': settings.OCEANPAYMENT_BACK_URL,
        'noticeUrl': settings.OCEANPAYMENT_NOTICE_URL,
        'methods': config.METHOD_NAME_CARD,
        'billing_firstName': snap['first_name'],
        'billing_lastName': snap['last_name'],
        'billing_email': snap['email'],
        'billing_country': snap['country'],
        'billing_state': snap['state'],
        'billing_city': snap['city'],
        'billing_address': snap['address'],
        'billing_zip': snap['zip'],
        'billing_phone': snap['phone'],
        'billing_ip': snap['ip'],
    }
    params.update(snap.get('products', {}))
    params = signatures.normalize_fields(params)   # the sent values == the signed values
    params['signValue'] = signatures.sign_request(params, config.secure_code())
    return params


def _prepare_body(attempt):
    return {
        'attempt_id': str(attempt.id),
        'state': attempt.state.lower(),
        'amount': '%.2f' % attempt.expected_amount,
        'currency': attempt.currency,
        'environment': config.environment(),
        'params': build_params(attempt),
    }


def _in_progress(order, **extra):
    return ServiceError(
        409, 'payment_in_progress',
        'A payment for this order is still being processed. Please wait a minute and check '
        'your email before trying again. Do not pay twice.',
        payment_state='unresolved', order_number=order.order_number, **extra)


def _problem(problem):
    http_status, code, message, *rest = problem
    return ServiceError(http_status, code, message, **(rest[0] if rest else {}))


def prepare_attempt(owned_q, order_id, data, client_ip):
    """Create (or replay) the card attempt for the caller's order. Returns the 200 body.
    ``owned_q``: Q over OrderInfo describing what the caller may pay for (access.py)."""
    if not config.ready():      # the kill switch stops NEW payments only
        raise ServiceError(503, 'oceanpayment_disabled', 'Card payments are not available.')
    key = data.get('idempotency_key')
    if not isinstance(key, str) or not IDEM_KEY.match(key):
        raise ServiceError(400, 'invalid_request', 'idempotency_key must be a unique token.')
    try:
        order_id = int(order_id)
    except (TypeError, ValueError):
        raise ServiceError(400, 'invalid_request', 'order_id is required.')

    created = None
    with transaction.atomic():
        # Lock FIRST (order row), then judge ownership on the committed state.
        locked = OrderInfo.objects.select_for_update().filter(pk=order_id).first()
        if locked is None or not OrderInfo.objects.filter(owned_q, pk=order_id).exists():
            raise ServiceError(404, 'order_not_found', 'Order not found')
        order = locked

        same_key = OceanPaymentAttempt.objects.filter(order=order, idempotency_key=key).first()
        if same_key is not None:
            return _replay(order, same_key, data.get('billing'), client_ip, same_key=True)

        _require_payable(order)

        live = OceanPaymentAttempt.objects.select_for_update().filter(
            order=order, state__in=OceanPaymentAttempt.LIVE_STATES).first()
        if live is not None:
            return _replay(order, live, data.get('billing'), client_ip, same_key=False)

        problem = payments.payable_state_problem(order, allow_ocean_attempt=True)
        if problem:                              # items, quote, coupon rules
            raise _problem(problem)
        amount = payments.expected_amount(order.total_amount)
        if amount <= 0:
            raise ServiceError(409, 'order_not_payable', 'This order has nothing to pay.')

        if payments.ORDER_CURRENCY != USD:       # hard USD lock (see is_usd)
            raise ServiceError(409, 'currency_not_supported',
                               'Card payments are only available in USD.')
        snapshot = resolve_billing(order, data.get('billing'), client_ip)
        snapshot['products'] = _products(order)
        merchant_ref = '%s-%s' % (order.order_number, secrets.token_hex(3).upper())
        try:
            with transaction.atomic():
                created = OceanPaymentAttempt.objects.create(
                    order=order, method=config.METHOD_CARD, terminal=config.terminal(),
                    merchant_ref=merchant_ref, state=OceanPaymentAttempt.INITIATING,
                    expected_amount=amount, currency=USD,
                    idempotency_key=key, billing_snapshot=snapshot)
        except IntegrityError:
            raise _in_progress(order)
    # Committed: the attempt exists before the browser ever sees the signed parameters.
    OceanPaymentAttempt.objects.filter(
        pk=created.pk, state=OceanPaymentAttempt.INITIATING).update(
        state=OceanPaymentAttempt.READY, updated_at=timezone.now())
    created.refresh_from_db()
    if created.state != OceanPaymentAttempt.READY:
        # released / closed between the commit and now: never hand out parameters for it
        raise ServiceError(409, 'attempt_closed',
                           'That payment attempt is finished. Please start a new one.',
                           attempt_id=str(created.id))
    logger.info('Oceanpayment attempt %s prepared for order %s', created.id, order.pk)
    return _prepare_body(created)


def _require_payable(order):
    """Eligibility of the (locked) order for handing out / continuing card parameters."""
    problem = payments.payable_state_problem(order, check_quote=False, allow_ocean_attempt=True)
    if problem:
        raise _problem(problem)
    if order.paypal_attempt_id or order.paypal_attempt_started_at or order.paypal_order_id:
        # PayPal may hold an order for this checkout: the marker is permanent (staff release).
        raise _in_progress(order)
    if order.paypal_checkout_version != payments.CHECKOUT_VERSION:
        raise ServiceError(409, 'order_not_payable',
                           'This checkout is out of date. Please start it again.',
                           payment_state='none')


BILLING_KEYS = ('first_name', 'last_name', 'email', 'country', 'state', 'city', 'address',
                'zip', 'phone')


def _replay(order, attempt, billing, client_ip, *, same_key):
    """Answer for an attempt that already exists (same idempotency key, or the order's one live
    attempt). Unused parameters (INITIATING / READY) are only handed out again when the order is
    STILL payable, the amount is unchanged and the request describes the SAME billing details as
    the stored snapshot; we cannot know whether the browser already submitted them to
    Oceanpayment, so anything different is refused rather than silently swapped."""
    if attempt.state in (OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY):
        if not same_key:
            # A DIFFERENT key never receives another attempt's parameters, whatever the billing:
            # the earlier parameters may already be with the browser / Oceanpayment.
            raise _in_progress(order, attempt_id=str(attempt.id))
        if _has_success_claim(attempt):
            # A signed success back / notice already exists (e.g. its confirming query timed out
            # and the attempt is still READY): the card may have been charged. NEVER hand the
            # parameters out again; settlement / review continues through the normal paths.
            raise _in_progress(order, attempt_id=str(attempt.id))
        _require_payable(order)
        if OceanPaymentAttempt.objects.filter(
                order=order, state__in=OceanPaymentAttempt.LIVE_STATES).exclude(
                pk=attempt.pk).exists():
            # another attempt (e.g. a late success parked in REVIEW) holds unresolved money
            raise _in_progress(order, attempt_id=str(attempt.id))
        problem = payments.payable_state_problem(order, allow_ocean_attempt=True)  # full quote
        if problem:
            raise _problem(problem)
        if attempt.expected_amount != payments.expected_amount(order.total_amount):
            raise ServiceError(409, 'checkout_changed',
                               'Your checkout changed. Please review it and try again.',
                               payment_state='unresolved')
        wanted = resolve_billing(order, billing, client_ip)
        stored = attempt.billing_snapshot or {}
        if any(wanted.get(k) != stored.get(k) for k in BILLING_KEYS):
            raise ServiceError(409, 'idempotency_conflict',
                               'This request key was already used with different details.',
                               attempt_id=str(attempt.id))
        return _prepare_body(attempt)
    if attempt.state in (OceanPaymentAttempt.PENDING, OceanPaymentAttempt.UNKNOWN,
                         OceanPaymentAttempt.REVIEW):
        raise _in_progress(order, attempt_id=str(attempt.id))
    if attempt.state == OceanPaymentAttempt.SUCCEEDED:
        raise ServiceError(409, 'order_paid', 'This order has already been paid.',
                           payment_state='paid', attempt_id=str(attempt.id))
    raise ServiceError(409, 'attempt_closed',
                       'That payment attempt is finished. Please start a new one.',
                       attempt_id=str(attempt.id))


# ── events ────────────────────────────────────────────────────────────────────

def _mask_card(value):
    """Only Oceanpayment's own mask (6 digits + stars + 4 digits) is kept; anything else (an
    unmasked number from a forged message, free text) is reduced to the last four digits."""
    value = str(value or '').strip()
    if _MASKED_CARD.match(value):
        return value
    digits = re.sub(r'\D', '', value)
    return ('***' + digits[-4:]) if len(digits) >= 4 else ''


def _event_payload(fields, allowed=EVENT_FIELDS):
    payload = {k: str(fields.get(k, ''))[:200] for k in allowed if k in fields}
    if 'card_number' in payload:
        payload['card_number'] = _mask_card(payload['card_number'])
    return payload


_SAFE_CHARS = re.compile(r'[^A-Za-z0-9 _.:/+-]')
_UNVERIFIED_LIMITS = {'notice_type': 30, 'push_dateTime': 25, 'order_number': 50,
                      'order_currency': 6, 'order_amount': 14, 'payment_id': 50,
                      'payment_status': 3}


def _unverified_fields(fields):
    """Unsigned input: keep only the fixed keys, strip everything but a tight character set
    and truncate each value to a per-field limit."""
    out = {}
    for key, limit in _UNVERIFIED_LIMITS.items():
        if key in fields:
            out[key] = _SAFE_CHARS.sub('', str(fields.get(key, '')))[:limit]
    return out


def _record_event(attempt, source, fields, *, verified, outcome='', allowed=EVENT_FIELDS):
    """Store the whitelisted message once (a redelivery of the same message is a no-op)."""
    payload = _event_payload(fields, allowed)
    # The raw message stays in ``payload`` (audit); the searchable status column is normalised the
    # same way handle_back/_handle_notice decide success (strip) BEFORE the 10-char cut.
    stored_status = str(payload.get('payment_status', payload.get('payment_results', ''))).strip()
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    event, created = OceanPaymentEvent.objects.get_or_create(
        source=source, payload_hash=digest,
        defaults=dict(attempt=attempt, notice_type=payload.get('notice_type', '')[:40],
                      verified=verified, payment_id=payload.get('payment_id', '')[:50],
                      payment_status=stored_status[:10],
                      payload=payload, outcome=outcome[:60]))
    if not created and outcome and event.outcome != outcome:
        OceanPaymentEvent.objects.filter(pk=event.pk).update(outcome=outcome[:60])
    return event, created


# Hourly caps. Money-related alerts have their own budget so that a flood of low-value
# messages (unverified refund notices, ...) can never use up the capacity for payment incidents.
ALERT_BUDGET = {'critical': 30, 'info': 10}


def _alert(subject, body, dedupe_key, *, critical=True):
    """Staff e-mail, deduplicated for a day and rate-limited per class (a public endpoint must not
    be a mail cannon). Failure to send never breaks processing."""
    kind = 'critical' if critical else 'info'
    try:
        if not cache.add('ocean-alert-' + hashlib.sha256(dedupe_key.encode()).hexdigest(),
                         1, 24 * 3600):
            return
        hour_key = 'ocean-alert-%s-hour-%s' % (kind, timezone.now().strftime('%Y%m%d%H'))
        cache.add(hour_key, 0, 3700)
        if cache.incr(hour_key) > ALERT_BUDGET[kind]:
            logger.error('Oceanpayment alert suppressed (rate limit): %s', subject)
            return
    except Exception:       # a broken cache must not suppress the alert
        logger.exception('Oceanpayment alert dedupe failed')
    logger.error('OCEANPAYMENT ALERT: %s', subject)
    try:
        from django.core.mail import mail_admins
        mail_admins('ELW: ' + subject, body, fail_silently=True)
    except Exception:
        logger.exception('Could not e-mail staff about Oceanpayment event')


def _touch(attempt_pk, **updates):
    """Queryset update that still maintains ``updated_at`` (auto_now is bypassed by update())."""
    OceanPaymentAttempt.objects.filter(pk=attempt_pk).update(updated_at=timezone.now(), **updates)


# ── notice (webhook) ──────────────────────────────────────────────────────────

def handle_notice(fields, query=None):
    """Process a parsed webhook body. Returns True to acknowledge ("receive-ok"); raises on a
    transient/unexpected failure after a signature-verified transaction, so the view answers
    500 and Oceanpayment redelivers (5 attempts over 24h; reconcile_oceanpayment is the backstop).
    ``query`` is an injectable replacement for ``client.query_order`` (tests)."""
    notice_type = (fields.get('notice_type') or '').strip().lower()
    if notice_type != 'transaction':
        return _handle_other_notice(notice_type, fields)
    secure = config.secure_code()
    if not signatures.verify_result(fields, secure):
        logger.warning('Oceanpayment notice rejected: bad signature (ref %s)',
                       str(fields.get('order_number', ''))[:40])
        return True
    return process_transaction(fields, source='notice', query=query)


def _handle_other_notice(notice_type, fields):
    """Refund / dispute / chargeback / high-risk / fraud / customs notices. They never settle
    anything. Their signature structures differ and are not verified here, so such a message is
    only recorded (minimal fields, capped per attempt, low-priority alert) when it names one of
    OUR attempts; anything else is logged and dropped so the public URL cannot be used to fill
    the database or the mailbox."""
    ref = str(fields.get('order_number', ''))[:50]
    attempt = OceanPaymentAttempt.objects.filter(merchant_ref=ref).first() if ref else None
    if attempt is None:
        logger.warning('Oceanpayment %r notice ignored: unknown reference', notice_type[:30])
        return True
    with transaction.atomic():
        # Row lock on the attempt serialises count + insert: concurrent floods cannot overshoot.
        OceanPaymentAttempt.objects.select_for_update().filter(pk=attempt.pk).first()
        if OceanPaymentEvent.objects.filter(
                attempt=attempt, verified=False).count() >= MAX_UNVERIFIED_EVENTS_PER_ATTEMPT:
            logger.warning('Oceanpayment unverified notice dropped: cap reached for attempt %s',
                           attempt.id)
            return True
        event, created = _record_event(attempt, 'notice', _unverified_fields(fields),
                                       verified=False, outcome='non_transaction_notice',
                                       allowed=UNVERIFIED_FIELDS)
    if created:
        _alert('Oceanpayment %s notice for %s' % (notice_type[:30] or 'unknown', ref),
               'Oceanpayment sent a "%s" notice for order reference %s (attempt %s, order %s). '
               'It was NOT applied automatically and its signature was not verified. Check the '
               'Oceanpayment back office, and refund / dispute handling by hand.'
               % (notice_type[:30], ref, attempt.id, attempt.order_id),
               'other-%s' % event.payload_hash, critical=False)
    return True


def _money(value):
    return payments.parse_money(value) if isinstance(value, str) else None


USD = 'USD'


def is_usd(value):
    """Hard USD lock. Oceanpayment's production terminal accepts 40+ currencies, so the ONLY
    thing that keeps a non-USD payment out is us: exact ``USD`` after trimming (any case from the
    wire, but never an empty value or another code)."""
    return isinstance(value, str) and value.strip().upper() == USD


def _non_usd_alert(attempt, fields, source):
    """A verified message (notice / back / query) names a currency other than USD."""
    logger.error('Oceanpayment %s for attempt %s names currency %s, not USD', source,
                 attempt.id, str(fields.get('order_currency'))[:6])
    _alert('Oceanpayment non-USD currency for %s' % attempt.merchant_ref,
           'A signature-verified Oceanpayment %s for %s (order %s) names currency %s. This store '
           'only sells in USD, so NOTHING was settled automatically: a success is parked for '
           'review, and the payment must be checked / refunded in the Oceanpayment back office.'
           % (source, attempt.merchant_ref, attempt.order_id,
              str(fields.get('order_currency'))[:6]),
           'non-usd-%s-%s-%s' % (attempt.pk, source, str(fields.get('order_currency'))[:6]))


def _payment_amount(fields):
    """(present, value) of ``payment_amount``. Oceanpayment (2026-12-21): the signed
    ``order_amount`` is authoritative and ``payment_amount`` is NOT guaranteed (the status query
    never returns it). Missing / empty / the literal "null" => not present, which is normal and
    never suspicious. Present but unparsable => (True, None)."""
    raw = fields.get('payment_amount')
    if raw is None:
        return False, None
    text = str(raw).strip()
    if text == '' or text.lower() in ('null', 'none'):
        return False, None
    return True, _money(text)


def _mismatches(attempt, fields):
    """Reasons a signature-verified message does not describe OUR payment."""
    problems = []
    if fields.get('account') != config.account():
        problems.append('account differs')
    if fields.get('terminal') != attempt.terminal:
        problems.append('terminal differs')
    if not is_usd(fields.get('order_currency')) or attempt.currency != USD:
        problems.append('currency %s is not %s' % (str(fields.get('order_currency'))[:6], USD))
    amount = _money(fields.get('order_amount'))
    if amount is None or amount != attempt.expected_amount:
        problems.append('amount %s differs from the expected %s'
                        % (str(fields.get('order_amount'))[:12], attempt.expected_amount))
    return problems


def process_transaction(fields, source, query=None):
    """A signature-verified ``transaction`` notice.

    The notice signature is the same formula Oceanpayment uses for the browser's ``backUrl``
    POST and the SDK result, and ``payment_amount`` / ``notice_type`` are not signed, so a
    signed message proves only that Oceanpayment once produced it, NOT that it arrived by
    webhook. A notice therefore never settles anything by itself: it is stored as evidence, the
    attempt is kept protected (a claimed success moves INITIATING / READY / UNKNOWN to PENDING)
    and the verdict comes from an independent signed server-to-server status query
    (apply_query_result). When that query fails or is still pending, the attempt stays
    protected and reconcile_oceanpayment settles it later. Raises only on database trouble
    (-> 500, redelivery). Returns True (ack)."""
    ref = str(fields.get('order_number', ''))[:50]
    attempt0 = OceanPaymentAttempt.objects.filter(merchant_ref=ref).first() if ref else None
    if attempt0 is None:
        _record_event(None, source, fields, verified=True, outcome='unknown_reference')
        _alert('Oceanpayment payment for an unknown reference',
               'A signature-verified Oceanpayment %s (status %s, payment %s) names reference %s, '
               'which matches none of our attempts. NOTHING was marked paid. Check the '
               'Oceanpayment back office; refund or settle by hand.'
               % (source, str(fields.get('payment_status'))[:3],
                  str(fields.get('payment_id'))[:30], ref[:40]),
               'unknown-%s-%s' % (ref, fields.get('payment_id')))
        return True
    status = str(fields.get('payment_status', '')).strip()
    payment_id = str(fields.get('payment_id', '')).strip()[:50]

    with transaction.atomic():
        order = OrderInfo.objects.select_for_update().get(pk=attempt0.order_id)   # order FIRST
        attempt = OceanPaymentAttempt.objects.select_for_update().get(pk=attempt0.pk)
        problems = _mismatches(attempt, fields)
        if not is_usd(fields.get('order_currency')):
            _non_usd_alert(attempt, fields, source)
        later_outcome = ''
        if status == '1' and attempt.state == OceanPaymentAttempt.SUCCEEDED:
            # A signed success claim for an order that is ALREADY settled. It never settles
            # twice or touches the payment, but a different payment id / a charged amount that
            # differs (a PRESENT, conflicting one; an absent payment_amount is normal) must not vanish
            # silently.
            findings = _later_claim_findings(attempt, fields, payment_id, problems)
            if findings:
                _flag_later_claim(order, attempt, findings, source, payment_id, fields)
                later_outcome = 'late_claim_flagged'
        if attempt.state == OceanPaymentAttempt.SUCCEEDED and (
                not payment_id or attempt.payment_id == payment_id):
            _record_event(attempt, source, fields, verified=True,
                          outcome=later_outcome or 'success_noop')
            return True                       # a redelivery of what is already settled
        outcome = later_outcome or ('notice_mismatch' if problems else 'notice_unconfirmed')
        if problems:
            logger.error('Oceanpayment %s for attempt %s does not match our record (%s)',
                         source, attempt.id, '; '.join(problems))
        if status == '1':
            # protect the order while the claim is unconfirmed; a late claim on a closed attempt
            # jumps the reconcile queue instead of re-opening (a replacement may be live)
            if attempt.state in (OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY,
                                 OceanPaymentAttempt.UNKNOWN):
                _set_state(attempt, OceanPaymentAttempt.PENDING,
                           note='success notice awaiting confirmation by status query')
            elif attempt.state in (OceanPaymentAttempt.FAILED, OceanPaymentAttempt.CLOSED):
                _park_late_claim(attempt)
        _record_event(attempt, source, fields, verified=True, outcome=outcome)

    from .client import QueryError, query_order
    try:
        answer = (query or query_order)(attempt0.merchant_ref)
    except QueryError as exc:
        logger.warning('Oceanpayment status query after %s failed for attempt %s (%s); '
                       'left for reconcile', source, attempt0.id, str(exc)[:60])
        if status == '1':
            _alert('Oceanpayment success notice not confirmed for %s' % ref,
                   'A signed Oceanpayment %s claims a successful payment (%s) for %s, but the '
                   'status query could not be completed. The attempt stays protected and the '
                   'order cannot be paid again or cancelled meanwhile. %s'
                   % (source, payment_id[:30], ref, _retry_hint(attempt0.pk)),
                   'unconfirmed-%s-%s' % (attempt0.pk, payment_id))
        return True
    result = apply_query_result(attempt0.pk, answer, source=source)
    if status == '1' and result in ('not_found', 'not_found_noop', 'failed', 'failure_noop',
                                    'unknown_result', 'mismatch_ignored',
                                    'failure_ignored_after_success'):
        _alert('Oceanpayment success notice not confirmed for %s' % ref,
               'A signed Oceanpayment %s claims a successful payment (%s) for %s, but the '
               'server-to-server status query says: %s. NOTHING was marked paid; the attempt '
               'stays protected. Check the Oceanpayment back office.'
               % (source, payment_id[:30], ref, result),
               'unconfirmed-%s-%s' % (attempt0.pk, payment_id))
    return True


def _park_late_claim(attempt):
    """A signed success claim names an attempt that is already FAILED / CLOSED (called with order
    + attempt locked). The order must stay protected (no new card payment, no PayPal, no cancel)
    until the money question is answered, even if the status query fails or says "not found". REVIEW
    is live but outside the one-active-attempt constraint, so a replacement attempt cannot make
    this collide. A confirming status query still settles it; staff decide otherwise."""
    _set_state(attempt, OceanPaymentAttempt.REVIEW, note=LATE_CLAIM_NOTE)
    _touch(attempt.pk, last_checked_at=None)
    _alert('Oceanpayment late success claim for %s' % attempt.merchant_ref,
           'A signed Oceanpayment message claims a successful payment for %s (order %s) AFTER the '
           'attempt was closed. The attempt is parked in REVIEW and the order is protected (no '
           'retry, no cancel). A status query decides. %s'
           % (attempt.merchant_ref, attempt.order_id, _retry_hint(attempt.pk)),
           'late-claim-%s' % attempt.pk)


def _retry_hint(attempt_pk):
    """What really happens next to an unconfirmed attempt (for staff e-mails). Nothing here is
    scheduled by the application itself: the reconcile_oceanpayment cron job does the retrying."""
    attempt = OceanPaymentAttempt.objects.filter(pk=attempt_pk).first()
    if attempt is not None and attempt.state == OceanPaymentAttempt.REVIEW \
            and attempt.note == LATE_CLAIM_NOTE:
        return ('If the reconcile_oceanpayment job is scheduled with --apply, it asks Oceanpayment '
                'again about every %d minutes for up to 7 days (--late-days) and settles the '
                'order only when Oceanpayment confirms a clean sale. If it stays unconfirmed, '
                'or the job is not scheduled, nobody retries: check the Oceanpayment back office '
                'and settle or refund by hand.' % LATE_CLAIM_RECHECK_MINUTES)
    return ('If the reconcile_oceanpayment job is scheduled with --apply, it asks Oceanpayment '
            'again. Check the Oceanpayment back office if this repeats.')


def _later_claim_findings(attempt, fields, payment_id, problems=()):
    """A signed SUCCESS claim (notice or back) arrived for an attempt that is already settled
    (SUCCEEDED). Returns [(code, text, hard)]: ``hard`` findings flag the order for staff. A
    missing / empty / "null" ``payment_amount`` is NOT a finding (Oceanpayment: order_amount is
    authoritative, payment_amount is not guaranteed); a PRESENT one that differs is."""
    findings = []
    if payment_id and attempt.payment_id and payment_id != attempt.payment_id:
        findings.append(('payment_mismatch',
                         'a later signed success names payment %s, but the order was settled '
                         'with payment %s' % (payment_id[:30], attempt.payment_id[:30]), True))
    if problems:
        findings.append(('payment_mismatch',
                         'a later signed success does not match our record (%s)'
                         % '; '.join(problems)[:200], True))
    present, paid = _payment_amount(fields)
    if present and (paid is None or paid != attempt.expected_amount):
        findings.append(('payment_mismatch',
                         'a later signed success reports a charged amount of %s, the order '
                         'was settled for %s' % (str(fields.get('payment_amount'))[:12],
                                                 attempt.expected_amount), True))
    return findings


def _flag_later_claim(order, attempt, findings, source, payment_id, fields):
    """Record + alert (order and attempt locked). The payment, the attempt state and the order's
    payment status are NOT changed; hard findings only set needs_review and append to the note."""
    digest = hashlib.sha256('|'.join([source, payment_id, str(fields.get('payment_amount', '')),
                                      str(fields.get('order_amount', ''))]).encode()).hexdigest()[:16]
    hard = [(c, t) for c, t, is_hard in findings if is_hard]
    logger.error('Oceanpayment later %s success claim for settled attempt %s: %s', source,
                 attempt.id, '; '.join(c for c, _, _ in findings))
    if hard:
        note = '; '.join('[%s] %s' % r for r in hard)
        existing = order.review_note or ''
        if note not in existing:
            note = (existing + ' | ' + note) if existing else note
            OrderInfo.objects.filter(pk=order.pk).update(needs_review=True, review_note=note[:1000])
        else:
            OrderInfo.objects.filter(pk=order.pk).update(needs_review=True)
        _alert('Oceanpayment: conflicting later success claim for %s' % attempt.merchant_ref,
               'Order %s (attempt %s) is already PAID, but a later signed %s reports: %s. The '
               'payment and the order status were NOT changed; the order is flagged for review. '
               'Check the Oceanpayment back office (a second charge, or a wrong amount).'
               % (order.pk, attempt.merchant_ref, source, '; '.join(t for _, t in hard)),
               'later-claim-%s-%s' % (attempt.pk, digest))


def _finalize_after_commit(order_pk):
    """finalize_paid_order (cart cleanup + e-mail) runs once, after the paid transition
    committed, outside any lock."""
    try:
        payments.finalize_paid_order(OrderInfo.objects.get(pk=order_pk))
    except Exception:       # the money is recorded; a mail/cart hiccup must not trigger redelivery
        logger.exception('finalize_paid_order failed for order %s', order_pk)


def _set_state(attempt, state, payment_id='', note=''):
    updates = {'state': state}
    if payment_id and not attempt.payment_id:
        updates['payment_id'] = payment_id
    if note:
        updates['note'] = note[:500]
    if state not in OceanPaymentAttempt.LIVE_STATES and not attempt.closed_at:
        updates['closed_at'] = timezone.now()
    _touch(attempt.pk, **updates)
    attempt.refresh_from_db()


def _has_success_claim(attempt):
    """A signature-verified message of ours already claimed a successful payment."""
    # (also matches rows stored before the status was normalised: '1' with surrounding whitespace)
    return OceanPaymentEvent.objects.filter(
        attempt=attempt, verified=True, payment_status__regex=r'^\s*1\s*$'
    ).exclude(source='query').exists()


def _is_late_claim_review(attempt):
    return attempt.state == OceanPaymentAttempt.REVIEW and attempt.note == LATE_CLAIM_NOTE


def _escalate_late_claim(attempt, payment_id, what, detail, dedupe):
    """A late-success REVIEW attempt received financial / pre-authorisation evidence: take it out
    of the automatic reconcile queue (new note) and tell staff. Called with the attempt locked."""
    _set_state(attempt, OceanPaymentAttempt.REVIEW, payment_id,
               note=(LATE_CLAIM_MANUAL_PREFIX + what)[:200])
    _alert('Oceanpayment late success needs manual handling: %s' % attempt.merchant_ref,
           'Attempt %s (order %s) was parked after a late signed success claim and was waiting '
           'for an automatic status check. Oceanpayment now reports %s. Automatic settlement is '
           'OFF for this attempt: a later ordinary "success" answer will NOT settle it. Decide '
           'in the Oceanpayment back office (refund / dispute / pre-authorisation).'
           % (attempt.merchant_ref, attempt.order_id, detail),
           'late-manual-%s-%s' % (attempt.pk, dedupe))


def _late_claim_manual_signal(result, auth_status, fields):
    """(what, detail, dedupe) when a verified answer carries financial flags / pre-authorisation
    evidence that must take a late-success REVIEW out of the automatic queue, else None."""
    if result == '0':
        flags = [k for k in FINANCIAL_FLAGS if str(fields.get(k, '')).strip() not in ('', '0')]
        if flags:
            return ('failed answer with financial flag(s): %s' % ', '.join(flags),
                    'a failed answer with %s' % ', '.join(flags), 'flags')
    elif result == '-1' and auth_status in ('1', '3'):
        return ('pre-authorisation (authType %s) reported pending' % auth_status,
                'a pending pre-authorisation (authType %s)' % auth_status, 'preauth')
    return None


def _apply_failure(attempt, payment_id, fields):
    flags = [k for k in FINANCIAL_FLAGS if str(fields.get(k, '')).strip() not in ('', '0')]
    if flags and _is_late_claim_review(attempt):
        _escalate_late_claim(attempt, payment_id,
                             'failed answer with financial flag(s): %s' % ', '.join(flags),
                             'a failed answer with %s' % ', '.join(flags), 'flags')
        return 'review_late_claim_flags'
    if attempt.state in (OceanPaymentAttempt.SUCCEEDED, OceanPaymentAttempt.REVIEW):
        return 'failure_ignored_after_success'      # success is never downgraded
    if flags:
        # a "failed" answer that also reports a refund / chargeback / duplicate: ambiguous money.
        # FAILED would allow retry / cancel, so park it for staff (live, protected).
        _set_state(attempt, OceanPaymentAttempt.REVIEW, payment_id,
                   note=('failed answer with financial flag(s): %s' % ', '.join(flags))[:200])
        _alert('Oceanpayment failed answer with financial flags for %s' % attempt.merchant_ref,
               'The status query for %s (order %s) says failed but also reports %s. The attempt is '
               'parked in REVIEW and the order stays protected. Check the Oceanpayment back office.'
               % (attempt.merchant_ref, attempt.order_id, ', '.join(flags)),
               'failflags-%s' % attempt.pk)
        return 'review_failed_with_flags'
    if _has_success_claim(attempt):
        # Signed success notice/back vs. a failed status answer: unresolved money. FAILED would
        # allow retry / cancellation, so park it in REVIEW (live, protected) for staff.
        _set_state(attempt, OceanPaymentAttempt.REVIEW, payment_id,
                   note='contradictory: success notice but status query says failed')
        _alert('Oceanpayment contradictory result for %s' % attempt.merchant_ref,
               'A signed Oceanpayment message claimed a successful payment for %s (order %s), '
               'but the status query now says failed. The attempt is parked in REVIEW and the '
               'order stays protected (no retry, no cancel). Check the Oceanpayment back office.'
               % (attempt.merchant_ref, attempt.order_id),
               'contradiction-%s' % attempt.pk)
        return 'review_contradictory'
    if attempt.state in (OceanPaymentAttempt.CLOSED, OceanPaymentAttempt.FAILED):
        return 'failure_noop'
    _set_state(attempt, OceanPaymentAttempt.FAILED, payment_id,
               note=str(fields.get('payment_details', ''))[:200])
    return 'failed'


def _apply_pending(attempt, payment_id, auth_type, fields):
    if auth_type in ('1', '3'):
        # Pre-authorisation (funds held, not captured): outside this integration -> staff.
        if _is_late_claim_review(attempt):
            _escalate_late_claim(attempt, payment_id,
                                 'pre-authorisation (authType %s) reported pending' % auth_type,
                                 'a pending pre-authorisation (authType %s)' % auth_type,
                                 'preauth')
            return 'review_late_claim_preauth'
        if attempt.state in (OceanPaymentAttempt.SUCCEEDED, OceanPaymentAttempt.REVIEW):
            return 'preauth_ignored'
        _set_state(attempt, OceanPaymentAttempt.REVIEW, payment_id,
                   note='pre-authorisation (authType %s) reported pending' % auth_type)
        _alert('Oceanpayment pre-authorisation for %s' % attempt.merchant_ref,
               'Oceanpayment reports a pending pre-authorisation (authType %s) for %s, order %s. '
               'This integration only handles sales: decide in the Oceanpayment back office.'
               % (auth_type, attempt.merchant_ref, attempt.order_id),
               'preauth-%s-%s' % (attempt.pk, payment_id))
        return 'review_preauth'
    if attempt.state in (OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY,
                         OceanPaymentAttempt.UNKNOWN):
        _set_state(attempt, OceanPaymentAttempt.PENDING, payment_id)
        return 'pending'
    return 'pending_noop'


def _signed_evidence_reasons(attempt, payment_id):
    """Every stored, signature-verified SUCCESS message (notice AND browser return) of this
    attempt is re-judged before ANY automatic settlement, whatever order the messages arrived
    in, so a conflict recorded earlier is never forgotten because a later status query happens
    to look clean:

    * a signed currency that is not USD, or a signed ``order_amount`` that differs from the
      amount we expected, sends the settlement to staff (``order_amount`` is authoritative);
    * ``payment_amount`` is not guaranteed (empty / "null" / absent is normal and fine), but a
      PRESENT one that differs from the signed order_amount or from the expected amount is a
      real inconsistency (only events naming this payment, or none, are judged for it)."""
    reasons = []
    events = OceanPaymentEvent.objects.filter(
        attempt=attempt, source__in=('notice', 'back'), verified=True, payment_status='1')
    for event in events.order_by('pk').iterator():       # every stored event counts: no row cap
        payload = event.payload or {}
        where = event.source
        if not is_usd(payload.get('order_currency')) or attempt.currency != USD:
            reasons.append(('payment_mismatch',
                            'a signed %s success names currency %s, not %s'
                            % (where, str(payload.get('order_currency'))[:6], USD)))
            break
        ordered = _money(payload.get('order_amount'))
        if ordered is None or ordered != attempt.expected_amount:
            reasons.append(('payment_mismatch',
                            'a signed %s success names order_amount %s, expected %s'
                            % (where, str(payload.get('order_amount'))[:12],
                               attempt.expected_amount)))
            break
        if payment_id and event.payment_id and event.payment_id != payment_id:
            continue          # another payment: judged by _payment_id_reasons
        present, paid = _payment_amount(payload)
        if present and (paid is None or paid != ordered or paid != attempt.expected_amount):
            logger.warning('Oceanpayment %s for attempt %s: payment_amount %s differs from '
                           'order_amount %s / expected %s', where, attempt.id,
                           str(payload.get('payment_amount'))[:12],
                           str(payload.get('order_amount'))[:12], attempt.expected_amount)
            reasons.append(('payment_mismatch',
                            'payment_amount %s differs from order_amount %s'
                            % (str(payload.get('payment_amount'))[:12],
                               str(payload.get('order_amount'))[:12])))
            break
    return reasons


def _payment_id_reasons(attempt, payment_id):
    """One merchant reference must mean one Oceanpayment payment. If a signed success message
    (notice / back) or an id we already stored names a DIFFERENT payment than the confirming
    status query, keep both as evidence and send the settlement to staff."""
    if not payment_id:
        return []
    # one DB query over ALL stored evidence (no row cap: an old conflicting event must count)
    others = set(OceanPaymentEvent.objects.filter(
        attempt=attempt, verified=True, payment_status='1').exclude(source='query')
        .exclude(payment_id='').exclude(payment_id=payment_id)
        .order_by().values_list('payment_id', flat=True).distinct()[:10])
    if (attempt.payment_id and attempt.payment_id != payment_id
            and attempt.state in (OceanPaymentAttempt.PENDING, OceanPaymentAttempt.UNKNOWN)):
        others.add(attempt.payment_id)       # (a FAILED / parked attempt keeps its old, failed id)
    if not others:
        return []
    return [('payment_mismatch', 'the status query names payment %s but other Oceanpayment '
                                 'evidence names %s' % (payment_id[:30],
                                                        ', '.join(sorted(o[:30] for o in others))))]


def _apply_success(order, attempt, fields, payment_id, auth_type, problems, source,
                   extra_reasons=()):
    """status 1, already confirmed by a signed status query. Returns (outcome, newly_paid).
    Called with order + attempt locked."""
    if attempt.state == OceanPaymentAttempt.SUCCEEDED and (
            not payment_id or attempt.payment_id == payment_id):
        return 'success_noop', False
    existing = OrderPayment.objects.filter(transaction_id=payment_id).first() if payment_id else None
    if existing is not None and existing.order_id == order.pk and attempt.state in (
            OceanPaymentAttempt.SUCCEEDED, OceanPaymentAttempt.REVIEW):
        return 'success_noop', False               # a redelivery of what is already recorded

    reasons = []
    if not payment_id:
        reasons.append(('payment_mismatch', 'success without a payment id'))
    reasons.extend(('payment_mismatch', p) for p in problems)
    reasons.extend(extra_reasons)
    if auth_type not in SUCCESS_AUTH_TYPES:
        reasons.append(('payment_mismatch', 'unexpected authType %r' % auth_type[:6]))
    gateway_amount = _money(fields.get('order_amount'))
    current = payments.expected_amount(order.total_amount)
    if attempt.expected_amount != current:
        # gateway amount == attempt amount == the order's CURRENT total, all three, or staff look
        reasons.append(('payment_mismatch',
                        'order total is now %s, the card payment was prepared for %s'
                        % (current, attempt.expected_amount)))
    elif gateway_amount is not None and gateway_amount != current:
        reasons.append(('payment_mismatch',
                        'gateway amount %s differs from the order total %s'
                        % (gateway_amount, current)))
    reasons.extend(_signed_evidence_reasons(attempt, payment_id))
    reasons.extend(_payment_id_reasons(attempt, payment_id))

    if existing is not None and existing.order_id != order.pk:
        # The same Oceanpayment payment id on another order: never settle two orders with it.
        _alert('Oceanpayment payment id reused across orders (%s)' % attempt.merchant_ref,
               'Payment %s is already recorded for another order; attempt %s (order %s) is '
               'parked for review.' % (payment_id[:30], attempt.merchant_ref, order.pk),
               'reused-%s-%s' % (attempt.pk, payment_id))
        _set_state(attempt, OceanPaymentAttempt.REVIEW, note='payment id already used elsewhere')
        return 'review_reused_payment_id', False

    # Overlap: a late success for an attempt that is no longer the order's one live attempt.
    others = OceanPaymentAttempt.objects.filter(
        order=order, state__in=OceanPaymentAttempt.LIVE_STATES).exclude(pk=attempt.pk)
    if others.exists():
        reasons.append(('overlapping_attempt',
                        'another card attempt (%s) is still open for this order'
                        % ', '.join(a.merchant_ref for a in others[:3])))
    if order.paypal_attempt_id or order.paypal_order_id:
        reasons.append(('overlapping_attempt', 'a PayPal attempt also exists for this order'))

    other_payment = (OrderPayment.objects.filter(order=order).exclude(
        transaction_id=payment_id).exists() or order.payment_status == 'PAID')
    duplicate = other_payment or (
        bool(attempt.payment_id) and attempt.payment_id != payment_id
        and attempt.state == OceanPaymentAttempt.SUCCEEDED)
    if duplicate:
        reasons.append(('duplicate_payment',
                        'a different Oceanpayment payment (%s) was captured for an order that '
                        'already has a payment' % payment_id[:30]))

    evidence = {
        'source': source, 'verified_by': 'oceanpayment-signature+status-query',
        'attempt_id': str(attempt.id), 'merchant_ref': attempt.merchant_ref,
        'expected_amount': str(attempt.expected_amount),
        'fields': _event_payload(fields),
    }
    snap_email = (attempt.billing_snapshot or {}).get('email', '')[:254]
    if not payment_id:      # nothing to key the payment row on: park the attempt for staff
        _set_state(attempt, OceanPaymentAttempt.REVIEW, note='success without payment id')
        OrderInfo.objects.filter(pk=order.pk).update(
            needs_review=True, review_note=('[payment_mismatch] success without payment id')[:1000])
        _alert('Oceanpayment success without payment id (%s)' % attempt.merchant_ref,
               'A signed success for %s carried no payment id; the order is flagged for review.'
               % attempt.merchant_ref, 'noid-%s' % attempt.pk)
        return 'review_no_payment_id', False
    try:
        with transaction.atomic():
            payment = OrderPayment.objects.create(
                transaction_id=payment_id, order=order, customer=order.customer,
                payment_gateway=GATEWAY, payment_method=METHOD,
                # the signed order amount (the status query carries no separate charged amount)
                transaction_amount=gateway_amount if gateway_amount is not None else Decimal('0'),
                currency=(str(fields.get('order_currency') or 'USD'))[:10],
                payer_email=snap_email, gateway_transaction_id=attempt.merchant_ref,
                payment_response=evidence, transaction_status='completed')
    except IntegrityError:
        # Re-read the row that is in the way before believing it is "our" payment.
        conflict = OrderPayment.objects.filter(transaction_id=payment_id).first()
        if conflict is None:
            raise                        # not a duplicate payment id: a real DB problem -> retry
        if conflict.order_id == order.pk and conflict.payment_gateway == GATEWAY:
            return 'success_noop', False
        _alert('Oceanpayment payment id conflict (%s)' % attempt.merchant_ref,
               'Payment %s collides with an existing payment row for order %s (gateway %s); '
               'attempt %s (order %s) is parked for review.'
               % (payment_id[:30], conflict.order_id, str(conflict.payment_gateway)[:20],
                  attempt.merchant_ref, order.pk),
               'conflict-%s-%s' % (attempt.pk, payment_id))
        _set_state(attempt, OceanPaymentAttempt.REVIEW, note='payment id conflict')
        return 'review_payment_conflict', False

    outcome = payments.apply_settlement(
        order, payment, evidence, reasons, duplicate=duplicate, payment_type=PAYMENT_TYPE,
        provider='Oceanpayment', provider_ref=attempt.merchant_ref, source=source)
    if outcome == 'paid':
        _set_state(attempt, OceanPaymentAttempt.SUCCEEDED, payment_id)
        if attempt.payment_id != payment_id:      # the settled payment is the one on record
            _touch(attempt.pk, payment_id=payment_id)
            attempt.refresh_from_db()
        return 'paid', True
    _set_state(attempt, OceanPaymentAttempt.REVIEW, payment_id,
               note=('duplicate payment' if outcome == 'duplicate' else 'needs review')[:100])
    return outcome, False


# ── query results (reconcile + back + notice confirmation) ─────────────────────

def _financial_flag_reasons(fields):
    """Refund / chargeback / duplicate indicators of a status answer. Anything but a plain '0'
    (including a missing indicator) is ambiguous money and goes to staff."""
    reasons = []
    for key in FINANCIAL_FLAGS:
        value = str(fields.get(key, '')).strip()
        if value == '0':
            continue
        if value == '':
            reasons.append(('payment_mismatch', '%s missing from the status answer' % key))
        else:
            reasons.append(('payment_mismatch', '%s is %s (refund / dispute / duplicate)'
                            % (key, value[:6])))
    return reasons


def apply_query_result(attempt_id, fields, source='reconcile'):
    """Apply a VERIFIED order-status query answer (client.query_order) to an attempt.

    ``source``: 'reconcile' (the management command), 'back' (browser return) or 'notice'
    (confirmation of a webhook notice). Only 'reconcile' may count "not found" answers.

    payment_results: 1 success, -1 pending, 0 failed, 2 not found, anything else unknown.
    Identity (account / terminal / currency / signed order amount) is validated before ANY
    state-changing answer. Success additionally needs auth_status '0' (a plain sale) and clean
    refund / chargeback / duplicate indicators, otherwise the verified payment is recorded and
    parked for staff. Not-found never closes an attempt unless auto-release is enabled and the
    spaced, post-TTL, evidence-free rules in _count_not_found hold. Returns an outcome string."""
    result = str(fields.get('payment_results', '')).strip()
    newly = None
    with transaction.atomic():
        attempt0 = OceanPaymentAttempt.objects.get(pk=attempt_id)
        order = OrderInfo.objects.select_for_update().get(pk=attempt0.order_id)
        attempt = OceanPaymentAttempt.objects.select_for_update().get(pk=attempt_id)
        now = timezone.now()
        _touch(attempt.pk, last_checked_at=now)
        if source == 'reconcile' and attempt.state == OceanPaymentAttempt.REVIEW \
                and attempt.note != LATE_CLAIM_NOTE:
            # The reconcile command only ever picks late-success REVIEWs (note LATE_CLAIM_NOTE).
            # Re-checked HERE under the order + attempt lock: while the query was in flight the
            # attempt moved to a manual-review reason (refund, conflict, ...): do not auto-settle.
            logger.warning('Oceanpayment reconcile skipped attempt %s: REVIEW reason changed',
                           attempt.id)
            return 'review_reason_changed'
        payment_id = str(fields.get('payment_id', '')).strip()[:50]
        auth_status = str(fields.get('auth_status', '')).strip()

        if result == '2':
            return _count_not_found(attempt, order, source, now)
        _touch(attempt.pk, not_found_count=0)
        problems = _mismatches(attempt, fields)
        if not is_usd(fields.get('order_currency')):
            _non_usd_alert(attempt, fields, source)

        if result == '1' and attempt.state == OceanPaymentAttempt.REVIEW \
                and attempt.note.startswith(LATE_CLAIM_MANUAL_PREFIX):
            # financial / pre-authorisation evidence already sent this one to staff: an ordinary
            # success answer must not undo that.
            _record_event(attempt, 'query', fields, verified=True,
                          outcome='manual_review_hold')
            return 'manual_review_hold'
        if result == '1':
            mapped = dict(fields)       # NO payment_amount: the query does not report one
            auth_type = '0' if auth_status == '0' else 'x'
            outcome, paid_now = _apply_success(
                order, attempt, mapped, payment_id, auth_type, problems, source,
                extra_reasons=_financial_flag_reasons(fields))
            _record_event(attempt, 'query', fields, verified=True, outcome=outcome)
            newly = order.pk if paid_now else None
        elif result in ('-1', '0'):
            if problems:
                outcome = 'mismatch_ignored'
                logger.error('Oceanpayment query for attempt %s does not match (%s); not applied',
                             attempt.id, '; '.join(problems))
                _alert('Oceanpayment message does not match attempt %s' % attempt.merchant_ref,
                       'A signed Oceanpayment status answer for %s (result %s) differs from our '
                       'record: %s. Not applied.'
                       % (attempt.merchant_ref, result, '; '.join(problems)),
                       'mismatch-%s-%s-%s' % (attempt.pk, result, payment_id))
                signal = (_late_claim_manual_signal(result, auth_status, fields)
                          if _is_late_claim_review(attempt) else None)
                if signal:
                    # the mismatch alert above stays; the money evidence must STILL leave the
                    # automatic queue so a later ordinary success cannot auto-settle it
                    _escalate_late_claim(attempt, payment_id, *signal)
                    outcome = 'mismatch_late_claim_manual'
            elif result == '-1':
                outcome = _apply_pending(attempt, payment_id, auth_status, fields)
            else:
                outcome = _apply_failure(attempt, payment_id, fields)
            _record_event(attempt, 'query', fields, verified=True, outcome=outcome)
        else:
            # Unfamiliar code: change nothing that matters, but make the attempt visible as
            # "we could not classify it" (still live, still protected).
            logger.warning('Oceanpayment query for attempt %s: unknown payment_results %r',
                           attempt.id, result[:6])
            if attempt.state in (OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY):
                _set_state(attempt, OceanPaymentAttempt.UNKNOWN,
                           note='unknown payment_results %r' % result[:6])
            return 'unknown_result'
    if newly is not None:
        _finalize_after_commit(newly)
    return outcome


def _count_not_found(attempt, order, source, now):
    """Handle a signed "payment_results=2" answer.

    Oceanpayment's docs do not define 2 as definitive non-existence (only observed in sandbox),
    so it is never trusted on its own. An answer is COUNTED only when it comes from
    reconcile_oceanpayment (not the browser's back request, not a notice confirmation), the
    attempt is still in its initial INITIATING / READY state with NO evidence of any kind (no
    payment id, no stored notice / back / query event, no payment on the order), is older than
    the TTL, and is at least OCEANPAYMENT_NOT_FOUND_MIN_SPACING_MINUTES after the previous
    counted answer. After two such answers the attempt is released (CLOSED) only when
    OCEANPAYMENT_AUTO_RELEASE_ENABLED is on (default off); otherwise staff are told once and the
    attempt simply stays protected (there is no manual release)."""
    attempt.refresh_from_db()
    if source != 'reconcile':
        return 'not_found'
    if attempt.state not in (OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY):
        return 'not_found_noop'
    if (attempt.payment_id or payments.has_payment_evidence(order)
            or attempt.events.exists()):
        return 'not_found_evidence'
    ttl = timedelta(hours=settings.OCEANPAYMENT_ATTEMPT_TTL_HOURS)
    if now - attempt.created_at <= ttl:
        return 'not_found_young'
    spacing = timedelta(minutes=getattr(settings, 'OCEANPAYMENT_NOT_FOUND_MIN_SPACING_MINUTES', 30))
    if attempt.last_not_found_at and now - attempt.last_not_found_at < spacing:
        return 'not_found_too_soon'
    count = attempt.not_found_count + 1
    _touch(attempt.pk, not_found_count=count, last_not_found_at=now)
    if count < 2:
        return 'not_found'
    if config.auto_release_enabled():
        _set_state(attempt, OceanPaymentAttempt.CLOSED,
                   note='no transaction at Oceanpayment after TTL (2 spaced signed not-found answers)')
        return 'closed'
    _alert('Oceanpayment attempt %s stays open (no transaction found)' % attempt.merchant_ref,
           'Attempt %s (order %s) is older than the TTL and Oceanpayment answered "not found" '
           'twice, at least %s apart. Automatic release is OFF and there is deliberately no '
           'manual release (duplicate-payment policy): the attempt stays protected. Check the '
           'Oceanpayment back office; it is only closed by the reconcile rules once '
           'OCEANPAYMENT_AUTO_RELEASE_ENABLED is on.'
           % (attempt.merchant_ref, order.pk, spacing),
           'release-eligible-%s' % attempt.pk, critical=False)
    return 'release_eligible_manual'


# ── back (browser return) ─────────────────────────────────────────────────────

def handle_back(fields, query=None):
    """Browser return POST. Verifies the signature and records the event; it NEVER marks anything
    paid by itself (only a verified status query can). When the attempt is still unconfirmed,
    asks Oceanpayment directly (``query`` is injectable for tests); that query can settle or
    fail an attempt but never counts towards a release.
    Returns the attempt id (str) when the message is genuine, else None."""
    if not signatures.verify_result(fields, config.secure_code()):
        logger.warning('Oceanpayment back rejected: bad signature')
        return None
    ref = str(fields.get('order_number', ''))[:50]
    attempt = OceanPaymentAttempt.objects.filter(merchant_ref=ref).first()
    if attempt is None:
        return None
    problems = _mismatches(attempt, fields)
    is_success = str(fields.get('payment_status', '')).strip() == '1'
    if problems:
        logger.error('Oceanpayment back for attempt %s does not match our record (%s)',
                     attempt.id, '; '.join(problems))
        if not is_usd(fields.get('order_currency')):
            _non_usd_alert(attempt, fields, 'back')
        if not is_success:
            return None
        # A signed SUCCESS that contradicts our record is kept as evidence (settlement re-judges
        # it, so a later clean status query cannot hide it); it is never applied by itself.
    if is_success:
        # Lock first (order, then attempt: the process_transaction order), THEN decide from the
        # state as it is now. The attempt row read above can be stale: another transaction may
        # have set it FAILED / CLOSED meanwhile, and a verified success must never end up next
        # to a FAILED attempt (which would let a new payment start).
        payment_id = str(fields.get('payment_id', '')).strip()[:50]
        with transaction.atomic():
            order = OrderInfo.objects.select_for_update().get(pk=attempt.order_id)
            locked = OceanPaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
            outcome = 'back_recorded'
            if locked.state in (OceanPaymentAttempt.FAILED, OceanPaymentAttempt.CLOSED):
                _park_late_claim(locked)
            elif locked.state == OceanPaymentAttempt.SUCCEEDED:
                findings = _later_claim_findings(locked, fields, payment_id, problems)
                if findings:
                    _flag_later_claim(order, locked, findings, 'back', payment_id, fields)
                    outcome = 'late_claim_flagged'
            if problems and outcome == 'back_recorded':
                outcome = 'back_mismatch'
            _record_event(locked, 'back', fields, verified=True, outcome=outcome)
        attempt.refresh_from_db()
        if problems:
            return None           # recorded as evidence only: no query, no link to the attempt
    else:
        _record_event(attempt, 'back', fields, verified=True, outcome='back_recorded')
    if attempt.state in (OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY,
                         OceanPaymentAttempt.UNKNOWN, OceanPaymentAttempt.PENDING,
                         OceanPaymentAttempt.REVIEW):
        from .client import QueryError, query_order
        try:
            answer = (query or query_order)(attempt.merchant_ref)
            apply_query_result(attempt.pk, answer, source='back')
        except QueryError:
            logger.warning('Oceanpayment status query after back failed for attempt %s', attempt.id)
        except DatabaseError:
            logger.exception('Oceanpayment back: database error for attempt %s', attempt.id)
    return str(attempt.id)


# ── status ────────────────────────────────────────────────────────────────────

_OUTCOME = {
    OceanPaymentAttempt.SUCCEEDED: 'paid',
    OceanPaymentAttempt.REVIEW: 'review',
    OceanPaymentAttempt.FAILED: 'failed',
    OceanPaymentAttempt.CLOSED: 'failed',
}


def status_body(attempt):
    outcome = _OUTCOME.get(attempt.state, 'processing')
    order = attempt.order
    retry = False
    if outcome == 'failed':
        retry = (order.payment_status == 'UNPAID' and order.order_status != 'CANCELED'
                 and not order.needs_review and not payments.has_payment_evidence(order)
                 and not payments.live_ocean_attempt_exists(order)
                 and not (order.paypal_attempt_id or order.paypal_order_id))
    return {
        'attempt_id': str(attempt.id),
        'outcome': outcome,
        'retry_allowed': retry,
        'order_id': order.pk,
        'order_number': order.order_number if outcome == 'paid' else None,
    }



def resume_body(attempt):
    """``status_body`` plus, ONLY when ``retry_allowed`` is true, a read-only snapshot of the same
    unpaid order so a customer who came back from a failed 3-D Secure page can pay it again.

    Nothing here is written, released or cancelled, and no secret / card data is included. The
    caller has already proven ownership of the order. The snapshot mirrors the totals that
    create_pending returned for this very order (the stored ones, never recomputed), so the
    checkout shows the server's numbers."""
    body = status_body(attempt)
    if not body['retry_allowed']:
        return body
    order = attempt.order
    sets = list(CompleteSet.objects.select_related('frame__product')
                .prefetch_related('frame__productPromotion').filter(order=order).order_by('pk'))
    if order.coupon_used_id:
        applied, bogo = 'coupon', Decimal('0')
    elif order.discount and order.discount > 0:
        applied, bogo = 'bogo', order.discount
    else:
        applied, bogo = None, Decimal('0')
    addr = order.address
    guest = order.customer_id is None
    body['resume'] = {
        'order_id': order.pk,
        'order_number': order.order_number,
        'sub_total': str(order.sub_total),
        'shipping_cost': str(order.shipping_cost),
        'customs_fee': str(order.customs_fee),
        'total_amount': str(order.total_amount),
        'coupon_code': order.coupon_used.code if order.coupon_used_id else None,
        'discount_amount': str(order.discount or Decimal('0')),
        'bogo_discount': str(bogo),
        'bogo_free_item_ids': bogo_free_item_ids(sets) if applied == 'bogo' else [],
        'applied_discount': applied,
        'complete_set_ids': sorted(cs.pk for cs in sets),
        'shipping_method': order.shipping_company,
        # Explicit identity of the order: a guest order carries its own email; a member order never does.
        'is_guest': guest,
        'email': order.email if guest else '',
        'address': None if addr is None else {
            'full_name': addr.full_name, 'phone': addr.phone, 'address': addr.address,
            'city': addr.city, 'province_state': addr.province_state,
            'country': addr.country, 'post_code': addr.post_code,
        },
    }
    return body