"""Oceanpayment business rules: prepare, webhook notice, browser back, status, query results.

Concurrency: every mutation locks the ``OrderInfo`` row FIRST (select_for_update), then the
attempt row, the same order as begin/attach/settle/cancel in Order.views and Order.payments.
Money is never dropped: a verified success that cannot be settled cleanly is recorded as an
OrderPayment, the order is parked ``needs_review`` and staff are e-mailed.

Logging: attempt id / merchant reference / status codes only. Never the request body, the
signature, the secure code, card or billing data.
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
from Order.service.order_service import normalize_country

from . import config, signatures

logger = logging.getLogger(__name__)

PAYMENT_TYPE = 'ocean_card'            # OrderInfo.payment_type (max_length 20)
GATEWAY = 'ocean_payment'
METHOD = 'credit_card'
ACK = 'receive-ok'
SUCCESS_AUTH_TYPES = ('0', '2')        # Sale; 3D Sale. 1/3 are pre-authorisations.
ISO2 = re.compile(r'^[A-Za-z]{2}$')
IDEM_KEY = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
_COUNTRY_ISO = {'United States': 'US', 'Canada': 'CA'}

# Whitelisted, non-secret fields kept on an event (the card number is masked by Oceanpayment).
EVENT_FIELDS = (
    'notice_type', 'push_dateTime', 'response_type', 'account', 'terminal', 'methods',
    'order_number', 'order_currency', 'order_amount', 'card_number', 'card_type', 'card_country',
    'payment_country', 'payment_id', 'payment_status', 'payment_authType', 'payment_details',
    'payment_solutions', 'payment_risk', 'payment_amount', 'payment_exchangeRate',
    'payment_results', 'auth_status', 'payment_dateTime')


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
    return signatures.normalize(value)[:limit] if value is not None else ''


def _split_name(full_name):
    parts = signatures.normalize(full_name).split()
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
    snap = {
        'first_name': (_clean(billing.get('first_name'), 50) if name_given else ship_first[:50]),
        'last_name': (_clean(billing.get('last_name'), 50) if name_given else ship_last[:50]),
        'email': pick('email', order.email, 255),
        'country': pick('country', ship_country, 2).upper(),
        'state': pick('state', addr.province_state if addr else '', 100),
        'city': pick('city', addr.city if addr else '', 500),
        'address': pick('address', addr.address if addr else '', 500),
        'zip': pick('zip', addr.post_code if addr else '', 50),
        'phone': pick('phone', addr.phone if addr else '', 50),
        'ip': _clean(client_ip, 50),
    }
    bad = []
    if not snap['first_name']:
        bad.append('first_name')
    if not snap['last_name']:
        bad.append('last_name')
    if not (1 <= len(snap['email']) <= 50):
        bad.append('email')
    if not ISO2.match(snap['country']):
        bad.append('country')
    if not snap['state']:
        bad.append('state')
    if bad:
        raise ServiceError(400, 'invalid_request',
                           'Please complete the billing details (%s).' % ', '.join(bad),
                           fields=bad)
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
    if not config.ready():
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
            return _replay(order, same_key)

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

        live = OceanPaymentAttempt.objects.select_for_update().filter(
            order=order, state__in=OceanPaymentAttempt.LIVE_STATES).first()
        if live is not None:
            return _replay(order, live)

        problem = payments.payable_state_problem(order, allow_ocean_attempt=True)
        if problem:                              # items, quote, coupon rules
            raise _problem(problem)
        amount = payments.expected_amount(order.total_amount)
        if amount <= 0:
            raise ServiceError(409, 'order_not_payable', 'This order has nothing to pay.')

        snapshot = resolve_billing(order, data.get('billing'), client_ip)
        snapshot['products'] = _products(order)
        merchant_ref = '%s-%s' % (order.order_number, secrets.token_hex(3).upper())
        try:
            with transaction.atomic():
                created = OceanPaymentAttempt.objects.create(
                    order=order, method=config.METHOD_CARD, terminal=config.terminal(),
                    merchant_ref=merchant_ref, state=OceanPaymentAttempt.INITIATING,
                    expected_amount=amount, currency=payments.ORDER_CURRENCY,
                    idempotency_key=key, billing_snapshot=snapshot)
        except IntegrityError:
            raise _in_progress(order)
    # Committed: the attempt exists before the browser ever sees the signed parameters.
    OceanPaymentAttempt.objects.filter(
        pk=created.pk, state=OceanPaymentAttempt.INITIATING).update(
        state=OceanPaymentAttempt.READY)
    created.refresh_from_db()
    logger.info('Oceanpayment attempt %s prepared for order %s', created.id, order.pk)
    return _prepare_body(created)


def _replay(order, attempt):
    """Answer for an attempt that already exists (same idempotency key, or the order's one live
    attempt): the same signed fields while it has not been used, else a clear refusal."""
    if attempt.state in (OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY):
        if attempt.expected_amount != payments.expected_amount(order.total_amount):
            raise ServiceError(409, 'checkout_changed',
                               'Your checkout changed. Please review it and try again.',
                               payment_state='unresolved')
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

def _event_payload(fields):
    return {k: str(fields.get(k, ''))[:200] for k in EVENT_FIELDS if k in fields}


def _record_event(attempt, source, fields, *, verified, outcome=''):
    """Store the whitelisted message once (a redelivery of the same message is a no-op)."""
    payload = _event_payload(fields)
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    event, created = OceanPaymentEvent.objects.get_or_create(
        source=source, payload_hash=digest,
        defaults=dict(attempt=attempt, notice_type=payload.get('notice_type', '')[:40],
                      verified=verified, payment_id=payload.get('payment_id', '')[:50],
                      payment_status=payload.get('payment_status',
                                                 payload.get('payment_results', ''))[:10],
                      payload=payload, outcome=outcome[:60]))
    if not created and outcome and event.outcome != outcome:
        OceanPaymentEvent.objects.filter(pk=event.pk).update(outcome=outcome[:60])
    return event, created


def _alert(subject, body, dedupe_key):
    """Staff e-mail, deduplicated for a day and rate-limited (a public endpoint must not be a
    mail cannon). Failure to send never breaks processing."""
    try:
        if not cache.add('ocean-alert-' + hashlib.sha256(dedupe_key.encode()).hexdigest(),
                         1, 24 * 3600):
            return
        hour_key = 'ocean-alert-hour-%s' % timezone.now().strftime('%Y%m%d%H')
        cache.add(hour_key, 0, 3700)
        if cache.incr(hour_key) > 30:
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


# ── notice (webhook) ──────────────────────────────────────────────────────────

def handle_notice(fields):
    """Process a parsed webhook body. Returns True to acknowledge ("receive-ok"); raises on a
    transient/unexpected failure after a signature-verified transaction, so the view answers
    500 and Oceanpayment redelivers (5 attempts over 24h; reconcile_oceanpayment is the backstop).
    """
    notice_type = (fields.get('notice_type') or '').strip().lower()
    if notice_type != 'transaction':
        return _handle_other_notice(notice_type, fields)
    secure = config.secure_code()
    if not signatures.verify_result(fields, secure):
        logger.warning('Oceanpayment notice rejected: bad signature (ref %s)',
                       str(fields.get('order_number', ''))[:40])
        return True
    return process_transaction(fields, source='notice')


def _handle_other_notice(notice_type, fields):
    """Refund / dispute / chargeback / high-risk / fraud / customs notices. They never settle
    anything. Their signature structures differ and are not verified here, so such a message is
    only recorded (and staff alerted) when it names one of OUR attempts; anything else is logged
    and dropped so the public URL cannot be used to fill the database or the mailbox."""
    ref = str(fields.get('order_number', ''))[:50]
    attempt = OceanPaymentAttempt.objects.filter(merchant_ref=ref).first() if ref else None
    if attempt is None:
        logger.warning('Oceanpayment %r notice ignored: unknown reference', notice_type[:30])
        return True
    event, created = _record_event(attempt, 'notice', fields, verified=False,
                                   outcome='non_transaction_notice')
    if created:
        _alert('Oceanpayment %s notice for %s' % (notice_type[:30] or 'unknown', ref),
               'Oceanpayment sent a "%s" notice for order reference %s (attempt %s, order %s). '
               'It was NOT applied automatically and its signature was not verified. Check the '
               'Oceanpayment back office, and refund / dispute handling by hand.'
               % (notice_type[:30], ref, attempt.id, attempt.order_id),
               'other-%s' % event.payload_hash)
    return True


def _money(value):
    return payments.parse_money(value) if isinstance(value, str) else None


def _mismatches(attempt, fields):
    """Reasons a signature-verified message does not describe OUR payment."""
    problems = []
    if fields.get('account') != config.account():
        problems.append('account differs')
    if fields.get('terminal') != attempt.terminal:
        problems.append('terminal differs')
    if (fields.get('order_currency') or '').upper() != attempt.currency:
        problems.append('currency %s is not %s' % (str(fields.get('order_currency'))[:6],
                                                   attempt.currency))
    amount = _money(fields.get('order_amount'))
    if amount is None or amount != attempt.expected_amount:
        problems.append('amount %s differs from the expected %s'
                        % (str(fields.get('order_amount'))[:12], attempt.expected_amount))
    return problems


def process_transaction(fields, source):
    """Apply a signature-verified transaction message (webhook notice). Idempotent and monotone:
    SUCCEEDED / REVIEW are never downgraded; a later success after FAILED / CLOSED is applied.
    Returns True when handled (ack), raises on database trouble (-> 500, redelivery)."""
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
    auth_type = str(fields.get('payment_authType', '')).strip()
    on_commit_paid = None

    with transaction.atomic():
        order = OrderInfo.objects.select_for_update().get(pk=attempt0.order_id)   # order FIRST
        attempt = OceanPaymentAttempt.objects.select_for_update().get(pk=attempt0.pk)
        problems = _mismatches(attempt, fields)
        outcome = 'ignored'

        if status == '1':
            outcome, paid_now = _apply_success(order, attempt, fields, payment_id, auth_type,
                                               problems, source)
            if paid_now:
                on_commit_paid = order.pk
        elif problems:
            outcome = 'mismatch_ignored'
            logger.error('Oceanpayment %s for attempt %s does not match (%s); not applied',
                         source, attempt.id, '; '.join(problems))
            _alert('Oceanpayment message does not match attempt %s' % attempt.merchant_ref,
                   'A signed Oceanpayment %s for %s (status %s) differs from our record: %s. '
                   'Not applied.' % (source, attempt.merchant_ref, status[:3], '; '.join(problems)),
                   'mismatch-%s-%s-%s' % (attempt.pk, status, payment_id))
        elif status == '0':
            outcome = _apply_failure(attempt, payment_id, fields)
        elif status == '-1':
            outcome = _apply_pending(attempt, payment_id, auth_type, fields)
        else:
            outcome = 'unknown_status'
            logger.warning('Oceanpayment %s for attempt %s: unknown status %r',
                           source, attempt.id, status[:6])
        _record_event(attempt, source, fields, verified=True, outcome=outcome)

    if on_commit_paid is not None:
        _finalize_after_commit(on_commit_paid)
    return True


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
    OceanPaymentAttempt.objects.filter(pk=attempt.pk).update(**updates)
    attempt.refresh_from_db()


def _apply_failure(attempt, payment_id, fields):
    if attempt.state in (OceanPaymentAttempt.SUCCEEDED, OceanPaymentAttempt.REVIEW):
        return 'failure_ignored_after_success'      # success is never downgraded
    if attempt.state in (OceanPaymentAttempt.CLOSED, OceanPaymentAttempt.FAILED):
        return 'failure_noop'
    _set_state(attempt, OceanPaymentAttempt.FAILED, payment_id,
               note=str(fields.get('payment_details', ''))[:200])
    return 'failed'


def _apply_pending(attempt, payment_id, auth_type, fields):
    if auth_type in ('1', '3'):
        # Pre-authorisation (funds held, not captured): outside this integration -> staff.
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


def _apply_success(order, attempt, fields, payment_id, auth_type, problems, source):
    """status 1. Returns (outcome, newly_paid). Called with order + attempt locked."""
    if attempt.state == OceanPaymentAttempt.SUCCEEDED and (
            not payment_id or attempt.payment_id == payment_id):
        return 'success_noop', False
    existing = OrderPayment.objects.filter(transaction_id=payment_id).first() if payment_id else None
    if existing is not None and existing.order_id == order.pk and attempt.state in (
            OceanPaymentAttempt.SUCCEEDED, OceanPaymentAttempt.REVIEW):
        return 'success_noop', False               # a redelivery of what is already recorded

    reasons = []
    if not payment_id:
        reasons.append(('payment_mismatch', 'success notice without a payment id'))
    reasons.extend(('payment_mismatch', p) for p in problems)
    if auth_type not in SUCCESS_AUTH_TYPES:
        reasons.append(('payment_mismatch', 'unexpected authType %r' % auth_type[:6]))
    paid_amount = _money(fields.get('payment_amount'))
    if paid_amount is None or paid_amount != _money(fields.get('order_amount')):
        reasons.append(('payment_mismatch',
                        'payment_amount %s differs from order_amount %s'
                        % (str(fields.get('payment_amount'))[:12],
                           str(fields.get('order_amount'))[:12])))

    if existing is not None and existing.order_id != order.pk:
        # The same Oceanpayment payment id on another order: never settle two orders with it.
        _alert('Oceanpayment payment id reused across orders (%s)' % attempt.merchant_ref,
               'Payment %s is already recorded for another order; attempt %s (order %s) is '
               'parked for review.' % (payment_id[:30], attempt.merchant_ref, order.pk),
               'reused-%s-%s' % (attempt.pk, payment_id))
        _set_state(attempt, OceanPaymentAttempt.REVIEW, note='payment id already used elsewhere')
        return 'review_reused_payment_id', False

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
        'source': source, 'verified_by': 'oceanpayment-signature',
        'attempt_id': str(attempt.id), 'merchant_ref': attempt.merchant_ref,
        'expected_amount': str(attempt.expected_amount),
        'fields': _event_payload(fields),
    }
    snap_email = (attempt.billing_snapshot or {}).get('email', '')[:254]
    if not payment_id:      # nothing to key the payment row on: park the attempt for staff
        _set_state(attempt, OceanPaymentAttempt.REVIEW, note='success without payment id')
        OrderInfo.objects.filter(pk=order.pk).update(
            needs_review=True, review_note=('[payment_mismatch] success notice without payment id')[:1000])
        _alert('Oceanpayment success without payment id (%s)' % attempt.merchant_ref,
               'A signed success for %s carried no payment id; the order is flagged for review.'
               % attempt.merchant_ref, 'noid-%s' % attempt.pk)
        return 'review_no_payment_id', False
    try:
        with transaction.atomic():
            payment = OrderPayment.objects.create(
                transaction_id=payment_id, order=order, customer=order.customer,
                payment_gateway=GATEWAY, payment_method=METHOD,
                transaction_amount=(paid_amount if paid_amount is not None
                                    else (_money(fields.get('order_amount')) or Decimal('0'))),
                currency=(str(fields.get('order_currency') or 'USD'))[:10],
                payer_email=snap_email, gateway_transaction_id=attempt.merchant_ref,
                payment_response=evidence, transaction_status='completed')
    except IntegrityError:
        # Another message recorded this payment id between our check and the insert.
        return 'success_noop', False

    outcome = payments.apply_settlement(
        order, payment, evidence, reasons, duplicate=duplicate, payment_type=PAYMENT_TYPE,
        provider='Oceanpayment', provider_ref=attempt.merchant_ref, source=source)
    if outcome == 'paid':
        _set_state(attempt, OceanPaymentAttempt.SUCCEEDED, payment_id)
        return 'paid', True
    _set_state(attempt, OceanPaymentAttempt.REVIEW, payment_id,
               note=('duplicate payment' if outcome == 'duplicate' else 'needs review')[:100])
    return outcome, False


# ── query results (reconcile + back handler) ──────────────────────────────────

def apply_query_result(attempt_id, fields):
    """Apply a VERIFIED order-status query answer (client.query_order) to an attempt.

    payment_results: 1 success, -1 pending, 0 failed, 2 not found, anything else unknown.
    Success is settled through the same path as a notice (auth_status must be '0': a plain
    sale); not-found counts towards closing the attempt, never closes it on its own; every
    other answer is logged and left alone. Returns a short outcome string."""
    result = str(fields.get('payment_results', '')).strip()
    with transaction.atomic():
        attempt0 = OceanPaymentAttempt.objects.get(pk=attempt_id)
        order = OrderInfo.objects.select_for_update().get(pk=attempt0.order_id)
        attempt = OceanPaymentAttempt.objects.select_for_update().get(pk=attempt_id)
        OceanPaymentAttempt.objects.filter(pk=attempt.pk).update(last_checked_at=timezone.now())
        payment_id = str(fields.get('payment_id', '')).strip()[:50]

        if result == '2':
            if attempt.state in OceanPaymentAttempt.LIVE_STATES and attempt.state != 'REVIEW':
                OceanPaymentAttempt.objects.filter(pk=attempt.pk).update(
                    not_found_count=attempt.not_found_count + 1)
            return _maybe_close(attempt, order)
        OceanPaymentAttempt.objects.filter(pk=attempt.pk).update(not_found_count=0)
        if result == '1':
            mapped = dict(fields)
            mapped['payment_status'] = '1'
            mapped['payment_authType'] = '0' if str(fields.get('auth_status', '')).strip() == '0' else 'x'
            mapped.setdefault('payment_amount', fields.get('order_amount', ''))
            problems = _mismatches(attempt, fields)
            outcome, paid_now = _apply_success(order, attempt, mapped, payment_id,
                                               mapped['payment_authType'], problems, 'query')
            _record_event(attempt, 'query', fields, verified=True, outcome=outcome)
            newly = order.pk if paid_now else None
        elif result == '-1':
            outcome = _apply_pending(attempt, payment_id, '0', fields)
            _record_event(attempt, 'query', fields, verified=True, outcome=outcome)
            newly = None
        elif result == '0':
            outcome = _apply_failure(attempt, payment_id, fields)
            _record_event(attempt, 'query', fields, verified=True, outcome=outcome)
            newly = None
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


def _maybe_close(attempt, order):
    """Release an unpaid attempt only when it is older than the TTL AND two consecutive signed
    "not found" answers were seen. Anything with a payment id / money evidence is never closed."""
    attempt.refresh_from_db()
    if attempt.state not in (OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY,
                             OceanPaymentAttempt.UNKNOWN, OceanPaymentAttempt.PENDING):
        return 'not_found_noop'
    ttl = timedelta(hours=settings.OCEANPAYMENT_ATTEMPT_TTL_HOURS)
    old_enough = timezone.now() - attempt.created_at > ttl
    if (old_enough and attempt.not_found_count >= 2 and not attempt.payment_id
            and not payments.has_payment_evidence(order)):
        _set_state(attempt, OceanPaymentAttempt.CLOSED,
                   note='no transaction at Oceanpayment after TTL (2 signed not-found answers)')
        return 'closed'
    return 'not_found'


# ── back (browser return) ─────────────────────────────────────────────────────

def handle_back(fields, query=None):
    """Browser return POST. Verifies the signature and records the event; it NEVER marks anything
    paid by itself (only a webhook notice or a verified status query can). When the attempt is
    still unconfirmed, asks Oceanpayment directly (``query`` is injectable for tests).
    Returns the attempt id (str) when the message is genuine, else None."""
    if not signatures.verify_result(fields, config.secure_code()):
        logger.warning('Oceanpayment back rejected: bad signature')
        return None
    ref = str(fields.get('order_number', ''))[:50]
    attempt = OceanPaymentAttempt.objects.filter(merchant_ref=ref).first()
    if attempt is None:
        return None
    if _mismatches(attempt, fields):
        logger.error('Oceanpayment back for attempt %s does not match our record', attempt.id)
        return None
    _record_event(attempt, 'back', fields, verified=True, outcome='back_recorded')
    if attempt.state in (OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY,
                         OceanPaymentAttempt.UNKNOWN, OceanPaymentAttempt.PENDING):
        from .client import QueryError, query_order
        try:
            answer = (query or query_order)(attempt.merchant_ref)
            apply_query_result(attempt.pk, answer)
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
