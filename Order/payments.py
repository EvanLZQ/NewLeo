"""PayPal verification and order settlement.

Everything that decides "this PayPal payment pays for that order" lives here so
the browser confirm endpoints, the PayPal webhook and the
``reconcile_paypal_orders`` command all apply the SAME rules:

* the PayPal order is always fetched from PayPal itself (the browser is never
  trusted for amount, status or currency);
* the capture must be COMPLETED (a PENDING capture is not money yet) and its
  amount must EQUAL the frozen order total, in USD (an over- or underpayment, a
  wrong currency or a duplicate capture is recorded and sent to staff review,
  never auto-fulfilled and never dropped);
* the PayPal order must belong to our order: ``custom_id``/``invoice_id`` equal
  our order number (see PayPalButton.tsx createOrder). Orders created by the
  previous frontend bundle carry neither; those are accepted from the signed-in
  / same-session browser confirm only, while ``PAYPAL_REQUIRE_ORDER_BINDING``
  is false (the default during the deploy window), and never by the webhook or
  the reconcile command (they have no session proving who is asking);
* money that has really been captured is NEVER dropped: if the order can no
  longer be shipped as-is (cancelled, no items, total changed), the payment is
  recorded, the order is flagged ``needs_review`` and staff are alerted.
"""
import logging
import re
from collections import namedtuple
from decimal import Decimal, InvalidOperation

import requests
from django.conf import settings
from django.db import IntegrityError, transaction

from General import coupon_rules
from .models import CompleteSet, OrderInfo, OrderPayment
from .service.order_service import OrderService, normalize_country

logger = logging.getLogger(__name__)

PAYPAL_API_BASE = (
    'https://api-m.paypal.com' if settings.PAYPAL_MODE == 'live'
    else 'https://api-m.sandbox.paypal.com'
)

# Currency every order is priced and charged in (PayPalButton.tsx sends
# currency_code "USD"; OrderPayment.currency defaults to 'USD').
ORDER_CURRENCY = 'USD'

# PayPal order ids are short alphanumeric strings. Anything else is rejected
# before it is stored or put into a URL.
PAYPAL_ID_RE = re.compile(r'^[A-Za-z0-9_-]{5,64}$')

# Checkout protocol version stamped on orders created under the mandatory
# attempt protocol (begin_paypal_attempt -> verified attach_paypal_order).
# NULL on an order = legacy / unclassified.
CHECKOUT_VERSION = 2

# PayPal statuses of an order the buyer has not approved yet (a fresh one that
# may be attached). APPROVED / COMPLETED must go through settlement instead.
PAYPAL_PRE_APPROVAL = {'CREATED', 'SAVED', 'PAYER_ACTION_REQUIRED'}


# ── PayPal REST ───────────────────────────────────────────────────────────────

def _get_paypal_access_token():
    resp = requests.post(
        f'{PAYPAL_API_BASE}/v1/oauth2/token',
        auth=(settings.PAYPAL_CLIENT_ID, settings.PAYPAL_CLIENT_SECRET),
        data={'grant_type': 'client_credentials'},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()['access_token']


def _fetch_paypal_order(paypal_order_id):
    """
    Fetch an order directly from PayPal's own servers: the only source of
    truth for whether a payment actually happened. Returns the parsed JSON,
    or None if the lookup fails for any reason (network error, bad
    credentials, PayPal outage, unknown order id, ...).
    """
    if not PAYPAL_ID_RE.match(str(paypal_order_id or '')):
        logger.warning('Refusing to look up malformed PayPal order id %r', paypal_order_id)
        return None
    try:
        token = _get_paypal_access_token()
        resp = requests.get(
            f'{PAYPAL_API_BASE}/v2/checkout/orders/{paypal_order_id}',
            headers={'Authorization': f'Bearer {token}'},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or data.get('id') != paypal_order_id:
            # PayPal answering for another order than the one asked about is
            # not a usable verification.
            logger.error('PayPal returned order %r when asked for %s',
                         data.get('id') if isinstance(data, dict) else None, paypal_order_id)
            return None
        return data
    except Exception:
        logger.exception('Failed to verify PayPal order %s', paypal_order_id)
        return None


# ── Verification ──────────────────────────────────────────────────────────────

Verification = namedtuple(
    'Verification',
    'ok error capture_id amount payer_email bound capture_pending retryable '
    'mismatch currency capture_ids problems purchase_unit_amount captures terminal')


LOOKUP_FAILED = 'Could not verify payment with PayPal'

# Provider states, by what the right reaction is. Temporary: PayPal will move on by itself,
# so a signed webhook is retried. Terminal: money will not (or no longer) arrive as a plain
# payment, retrying cannot change it: staff investigate. Anything else is unfamiliar: kept
# out of the order (conservative) and sent to staff, but never described as "pending".
ORDER_TEMPORARY_STATUSES = frozenset({'CREATED', 'SAVED', 'APPROVED', 'PAYER_ACTION_REQUIRED'})
ORDER_TERMINAL_STATUSES = frozenset({'VOIDED'})
CAPTURE_TEMPORARY_STATUSES = frozenset({'PENDING'})
CAPTURE_TERMINAL_STATUSES = frozenset({
    'DECLINED', 'DENIED', 'FAILED', 'REFUNDED', 'PARTIALLY_REFUNDED', 'VOIDED', 'REVERSED',
    'CANCELLED', 'CANCELED', 'EXPIRED'})


def _sibling_evidence(capture, status):
    """Breakdown entry for a capture that is not COMPLETED (its money state is unclear)."""
    amount = capture.get('amount')
    amount = amount if isinstance(amount, dict) else {}
    cid = capture.get('id')
    return {'id': cid if isinstance(cid, str) else None, 'status': status,
            'amount': str(amount.get('value'))[:32] if amount.get('value') is not None else None,
            'currency': str(amount.get('currency_code'))[:10]
            if amount.get('currency_code') is not None else None}


def _fail(error, **extra):
    base = dict(ok=False, error=error, capture_id=None, amount=None, payer_email='',
                bound=False, capture_pending=False, retryable=False, mismatch=False,
                currency=None, capture_ids=(), problems=(), purchase_unit_amount=None,
                captures=(), terminal=False)
    base.update(extra)
    return Verification(**base)


def parse_money(value):
    """A PayPal amount string as a finite, non-negative Decimal with at most two
    decimals, else None. Never rounds: 129.951 / NaN / Infinity / 1e2 / floats
    are rejected rather than coerced into agreement with the order total."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not re.fullmatch(r'\d{1,10}(\.\d{1,2})?', text):
        return None
    return Decimal(text)


def expected_amount(order_total):
    """The order's frozen payable total as a 2-decimal Decimal."""
    return Decimal(str(order_total)).quantize(Decimal('0.01'))


UnitReport = namedtuple(
    'UnitReport', 'unit shape_error ownership_error ownership_code amount_problems bound unit_amount')


def examine_purchase_unit(paypal_order, expected_total, order_number,
                          paypal_order_id=None, require_binding=True, strict=False):
    """Judge identity, ownership and the purchase-unit amount of an
    already-fetched PayPal order. Pure: no I/O. Distinguishes

    * ``shape_error``      unusable response (controlled failure),
    * ``ownership_error``  not provably OUR order (wrong id / merchant / binding),
    * ``amount_problems``  provably ours but the money terms are wrong.

    ``strict`` (every v2 checkout) makes the order-number binding mandatory
    whatever PAYPAL_REQUIRE_ORDER_BINDING says (that flag only keeps legacy,
    pre-binding orders settleable) and, in production, makes a configured
    PAYPAL_MERCHANT_ID mandatory instead of silently skipping the merchant check.
    """
    def report(**kw):
        base = dict(unit=None, shape_error=None, ownership_error=None, ownership_code=None,
                    amount_problems=[], bound=False, unit_amount=None)
        base.update(kw)
        return UnitReport(**base)

    if not isinstance(paypal_order, dict):
        return report(shape_error='Unexpected PayPal response shape')
    if paypal_order_id and paypal_order.get('id', paypal_order_id) != paypal_order_id:
        # (_fetch_paypal_order already refuses a response with no / another id.)
        return report(ownership_error='PayPal returned a different order than requested',
                      ownership_code='invalid_paypal_order')
    units = paypal_order.get('purchase_units')
    if not isinstance(units, list) or not units or not isinstance(units[0], dict):
        return report(shape_error='Unexpected PayPal response shape')
    unit = units[0]

    if strict:
        require_binding = True
    merchant_id = settings.PAYPAL_MERCHANT_ID
    if strict and not merchant_id and settings.PAYPAL_REQUIRE_MERCHANT_ID:
        logger.error('PAYPAL_MERCHANT_ID is not configured: refusing to attribute a PayPal '
                     'payment to a v2 checkout without merchant verification')
        return report(unit=unit,
                      ownership_error='PayPal merchant verification is not configured',
                      ownership_code='paypal_not_configured')
    payee = unit.get('payee')
    payee_merchant = payee.get('merchant_id') if isinstance(payee, dict) else None
    if merchant_id and payee_merchant != merchant_id:
        return report(unit=unit, ownership_error='PayPal payment was not made to this store',
                      ownership_code='paypal_binding_mismatch')

    bound = False
    if order_number:
        tags = [v for v in (unit.get('custom_id'), unit.get('invoice_id')) if v]
        if tags:
            if any(tag != order_number for tag in tags):
                return report(unit=unit,
                              ownership_error='PayPal payment belongs to a different order',
                              ownership_code='paypal_binding_mismatch')
            bound = True
        elif require_binding:
            return report(unit=unit,
                          ownership_error='PayPal payment is not linked to this order',
                          ownership_code='paypal_binding_mismatch')
        else:
            logger.warning(
                'Accepting unbound PayPal order for %s (pre-binding frontend bundle)',
                order_number)

    amount = unit.get('amount')
    if not isinstance(amount, dict):
        return report(unit=unit, shape_error='Unexpected PayPal response shape', bound=bound)
    value = parse_money(amount.get('value'))
    currency = amount.get('currency_code')
    if value is None or not isinstance(currency, str) or not currency:
        return report(unit=unit, shape_error='Unexpected PayPal response shape', bound=bound)

    problems = []
    if len(units) != 1:
        problems.append('PayPal order has %d purchase units (expected 1)' % len(units))
    if currency != ORDER_CURRENCY:
        problems.append('PayPal order currency is %s (expected %s)' % (currency, ORDER_CURRENCY))
    if value != expected_amount(expected_total) or value <= 0:
        problems.append('PayPal order amount is %s (expected %s)'
                        % (value, expected_amount(expected_total)))
    return report(unit=unit, amount_problems=problems, bound=bound, unit_amount=value)


def inspect_paypal_for_attachment(paypal_order, expected_total, order_number, paypal_order_id,
                                  strict=False):
    """Pre-payment validator (attach_paypal_order). None when the PayPal order
    may be attached, else (http_status, code, message)."""
    report = examine_purchase_unit(
        paypal_order, expected_total, order_number, paypal_order_id, require_binding=True,
        strict=strict)
    if report.shape_error:
        return 400, 'invalid_paypal_order', report.shape_error
    if report.ownership_error:
        status_code = {'invalid_paypal_order': 400,
                       'paypal_not_configured': 503}.get(report.ownership_code, 409)
        return status_code, report.ownership_code, report.ownership_error
    if report.amount_problems:
        return 409, 'paypal_amount_mismatch', '; '.join(report.amount_problems)
    status = paypal_order.get('status')
    if status in ('APPROVED', 'COMPLETED'):
        return (409, 'payment_in_progress',
                'This PayPal order was already approved; it must be settled, not attached.')
    if not isinstance(status, str) or status not in PAYPAL_PRE_APPROVAL:
        return 400, 'invalid_paypal_order', 'PayPal order is not in a payable state (%s)' % status
    return None


def inspect_paypal_order(paypal_order, expected_total, order_number=None,
                         require_binding=None, paypal_order_id=None, strict=False):
    """Settlement validator: judge an already-fetched PayPal order. Pure.

    ``ok``        completed, exact USD amount, one completed capture, ours.
    ``mismatch``  money WAS captured and the order is provably ours, but the
                  terms are wrong (amount, currency, extra units/captures): the
                  caller records the payment and sends it to staff review.
    anything else is a plain failure (not completed / not ours / unusable)."""
    if require_binding is None:
        require_binding = settings.PAYPAL_REQUIRE_ORDER_BINDING

    if not isinstance(paypal_order, dict):
        return _fail('PayPal payment not completed')
    if paypal_order.get('status') != 'COMPLETED':
        # Provably ours but PayPal's order has not reached COMPLETED yet (lookup lag
        # behind a signed capture webhook): temporary, so the webhook is retried.
        # Not provably ours (or unusable): a plain, permanent failure.
        early = examine_purchase_unit(
            paypal_order, expected_total, order_number, paypal_order_id, require_binding,
            strict=strict)
        provably_ours = not early.shape_error and not early.ownership_error
        order_status = paypal_order.get('status')
        if provably_ours and order_status in ORDER_TERMINAL_STATUSES:
            return _fail('PayPal order ended without a payment (status %s)' % order_status,
                         bound=early.bound, terminal=True)
        if provably_ours and order_status not in ORDER_TEMPORARY_STATUSES:
            return _fail('PayPal order is in an unrecognised status (%s)' % order_status,
                         bound=early.bound)
        return _fail('PayPal payment not completed', retryable=provably_ours)

    report = examine_purchase_unit(
        paypal_order, expected_total, order_number, paypal_order_id, require_binding,
        strict=strict)
    if report.shape_error:
        return _fail(report.shape_error)
    if report.ownership_error:
        return _fail(report.ownership_error)
    unit = report.unit

    try:
        captures = unit['payments']['captures']
        if not isinstance(captures, list) or not captures:
            raise IndexError('no captures')
    except (KeyError, IndexError, TypeError):
        # A COMPLETED order that is provably ours but lists no captures (yet) is PayPal's
        # lookup lagging behind the capture: temporary, retried, never a permanent rejection.
        return _fail('PayPal capture evidence is not available yet',
                     bound=report.bound, capture_pending=True, retryable=True)

    completed = []      # (capture_id, amount, currency)
    other_statuses = []
    sibling_captures = []   # (capture dict, status text) for every non-COMPLETED capture
    try:
        for capture in captures:
            if not isinstance(capture, dict):
                return _fail('Unexpected PayPal response shape')
            if capture.get('status') != 'COMPLETED':
                status_text = capture.get('status')
                other_statuses.append(
                    status_text if isinstance(status_text, str) and status_text else 'UNKNOWN')
                sibling_captures.append((capture, other_statuses[-1]))
                continue
            amount = parse_money(capture['amount']['value'])
            currency = capture['amount']['currency_code']
            capture_id = capture['id']
            if (amount is None or not isinstance(currency, str)
                    or not isinstance(capture_id, str) or not capture_id):
                return _fail('Unexpected PayPal response shape')
            completed.append((str(capture_id), amount, currency))
    except (KeyError, TypeError, AttributeError):
        return _fail('Unexpected PayPal response shape')

    if not completed:
        listed = ', '.join(other_statuses)
        if any(st in CAPTURE_TEMPORARY_STATUSES for st in other_statuses):
            return _fail('PayPal capture is not completed yet (status %s)' % listed,
                         bound=report.bound, capture_pending=True, retryable=True)
        if all(st in CAPTURE_TERMINAL_STATUSES for st in other_statuses):
            return _fail('PayPal capture ended without a completed payment (status %s)' % listed,
                         bound=report.bound, terminal=True)
        return _fail('PayPal capture is in an unrecognised status (%s)' % listed,
                     bound=report.bound)

    currencies = sorted({currency for _, _, currency in completed})
    mixed = len(currencies) > 1
    # Different currencies are never added together: the recorded total is then 0
    # in the placeholder currency MIXED and the per-capture breakdown is the evidence.
    captured_amount = (Decimal('0') if mixed else
                       sum((amount for _, amount, _ in completed), Decimal('0')))
    currency = 'MIXED' if mixed else currencies[0]
    captures_detail = tuple({'id': cid, 'amount': str(amt), 'currency': cur}
                            for cid, amt, cur in completed)
    captures_detail += tuple(_sibling_evidence(c, st) for c, st in sibling_captures)
    payer = paypal_order.get('payer')
    payer_email = payer.get('email_address') if isinstance(payer, dict) else ''
    if not isinstance(payer_email, str):
        payer_email = ''
    payer_email = payer_email[:254]
    capture_ids = tuple(cid for cid, _, _ in completed)

    problems = list(report.amount_problems)
    if len(completed) != 1:
        problems.append('%d completed captures (expected 1)' % len(completed))
    if other_statuses:
        # Single-capture checkout: ANY sibling capture that is not COMPLETED (pending, partly
        # or fully refunded, declined, unfamiliar...) is ambiguous money: never a normal
        # payment. Kept in the evidence and sent to staff.
        problems.append('additional capture(s) not COMPLETED: %s'
                        % ', '.join('%s (%s)' % (c.get('id'), st)
                                    for c, st in sibling_captures))
    if mixed:
        problems.append('captures in several currencies (%s)' % ', '.join(currencies))
    elif currency != ORDER_CURRENCY:
        problems.append('captured currency is %s (expected %s)' % (currency, ORDER_CURRENCY))
    if not mixed and captured_amount != expected_amount(expected_total):
        problems.append('captured amount is %s (expected %s)'
                        % (captured_amount, expected_amount(expected_total)))

    common = dict(capture_id=capture_ids[0], amount=captured_amount, payer_email=payer_email,
                  bound=report.bound, currency=currency, capture_ids=capture_ids,
                  purchase_unit_amount=report.unit_amount, captures=captures_detail)
    if problems:
        return _fail('Payment does not match the order: ' + '; '.join(problems),
                     mismatch=True, problems=tuple(problems), **common)
    return Verification(ok=True, error=None, capture_pending=False, retryable=False,
                        mismatch=False, problems=(), terminal=False, **common)


def verify_paypal_payment(paypal_order_id, expected_total,
                          order_number=None, require_binding=None, strict=False):
    paypal_order = _fetch_paypal_order(paypal_order_id)
    if paypal_order is None:
        return _fail('Could not verify payment with PayPal', retryable=True)
    return inspect_paypal_order(
        paypal_order, expected_total, order_number, require_binding, paypal_order_id,
        strict=strict)


def _verify_and_extract_capture(paypal_order_id, expected_total,
                                order_number=None, require_binding=None):
    """
    Back-compat wrapper: (capture_id, captured_amount, payer_email) on success,
    (None, None, error_message) on failure. The captured amount must now equal
    ``expected_total`` exactly (USD): an overpayment is a failure here, and
    settle_order_payment routes it to staff review instead.
    """
    result = verify_paypal_payment(
        paypal_order_id, expected_total, order_number, require_binding)
    if not result.ok:
        return None, None, result.error
    return result.capture_id, result.amount, result.payer_email


# ── "Is a payment on its way for this order?" ────────────────────────────────

def order_is_placed(order):
    """True once the order can no longer be treated as a cart-in-progress:
    paid, in manual review, or with any recorded payment."""
    return (order.payment_status != 'UNPAID'
            or order.needs_review
            or OrderPayment.objects.filter(order=order).exists())


def cancellation_block_reason(order):
    """Why this order must NOT be cancelled / detached automatically, or None
    when it provably never entered a payment attempt.

    A fail-closed LOCAL policy: no PayPal request is made and PayPal's own
    status (CREATED / SAVED / ...) is never trusted to authorise a release,
    because the buyer can approve in another window at any moment. Codes:
    PAID, REVIEW, PAYMENT_RECORDED, ATTACHED, ATTEMPT_STARTED, OCEAN_ATTEMPT, LEGACY.
    """
    if order.payment_status != 'UNPAID':
        return 'PAID'
    if OrderPayment.objects.filter(order=order).exists():
        return 'PAYMENT_RECORDED'
    if order.needs_review:
        # (no payment evidence: an unresolved attempt escalated to staff, or a
        # staff flag. Money may exist at PayPal, so it stays protected.)
        return 'REVIEW'
    if order.paypal_order_id:
        return 'ATTACHED'
    if order.paypal_attempt_id or order.paypal_attempt_started_at:
        return 'ATTEMPT_STARTED'
    if live_ocean_attempt_exists(order):
        # A card payment may be in progress at Oceanpayment (abandoned ones are released
        # only by reconcile_oceanpayment, after a TTL and two signed "not found" answers).
        return 'OCEAN_ATTEMPT'
    if order.paypal_checkout_version != CHECKOUT_VERSION:
        # Created before / outside the attempt protocol: we cannot prove that
        # no PayPal order exists, so it is protected (rollout compatibility).
        return 'LEGACY'
    return None


def live_ocean_attempt_exists(order):
    """True when the order has an Oceanpayment card attempt in a live state (Order.models.
    OceanPaymentAttempt.LIVE_STATES). Local state only; never contacts Oceanpayment."""
    from .models import OceanPaymentAttempt
    return OceanPaymentAttempt.objects.filter(
        order=order, state__in=OceanPaymentAttempt.LIVE_STATES).exists()


def payment_in_flight(order):
    """True when cancelling/detaching this unpaid order could strand real money
    (see cancellation_block_reason). Local state only; never calls PayPal."""
    return cancellation_block_reason(order) is not None


def has_payment_evidence(order):
    """True when money is known to have reached us / PayPal for this order: it
    is not UNPAID or a payment row exists. ``needs_review`` alone is NOT
    evidence (an unresolved attempt escalated to staff sets it too)."""
    return (order.payment_status != 'UNPAID'
            or OrderPayment.objects.filter(order=order).exists())


def attempt_state(order):
    """Derived, customer-safe state of an order's payment attempt:
    paid | received | cancelled | unresolved | attached | started | none.
    ``received`` only on verified payment evidence; ``unresolved`` means a
    PayPal payment may exist that we cannot see (escalated attempt, or a legacy
    checkout with no recorded PayPal id): not retryable, staff decide."""
    if order.payment_status == 'PAID':
        return 'paid'
    if has_payment_evidence(order):
        return 'received'
    if order.order_status == 'CANCELED':
        return 'cancelled'
    if order.needs_review:
        return 'unresolved'
    if live_ocean_attempt_exists(order):
        return 'unresolved'     # a card payment may exist: not retryable, not cancellable
    if order.paypal_order_id:
        return 'attached'
    if order.paypal_attempt_id:
        return 'started'
    if order.paypal_checkout_version != CHECKOUT_VERSION:
        return 'unresolved'
    return 'none'


def payable_state_problem(order, check_quote=True, allow_ocean_attempt=False):
    """None when ``order`` may open / continue a PayPal attempt, else
    (http_status, code, message[, extra_body_dict]). Called with the order row locked.
    ``check_quote=False`` stops after the cheap status checks (no re-pricing,
    no coupon rules). A live Oceanpayment card attempt makes the order not payable
    (409 order_not_payable, payment_state 'unresolved'), except for the Oceanpayment
    prepare step itself (``allow_ocean_attempt=True``: it resumes its own attempt)."""
    from General import coupon_rules
    if (order.payment_status != 'UNPAID' or order.order_status == 'CANCELED'
            or order.needs_review or OrderPayment.objects.filter(order=order).exists()):
        # payment_state lets the client tell "money may exist" (received / unresolved)
        # from a plainly dead checkout (cancelled / none) instead of guessing.
        return (409, 'order_not_payable',
                'This checkout is no longer active. Please go back and start again.',
                {'payment_state': attempt_state(order)})
    if not allow_ocean_attempt and live_ocean_attempt_exists(order):
        return (409, 'order_not_payable',
                'A card payment for this checkout is still open or being checked. '
                'Please do not pay again.',
                {'payment_state': 'unresolved'})
    if not order.total_amount or Decimal(str(order.total_amount)) <= 0:
        return 409, 'order_not_payable', 'This order has nothing to pay.'
    if not check_quote:
        return None
    from Product.availability import blocked_items, blocked_items_body
    blocked = blocked_items(order.completeset_set.select_related('frame'))
    if blocked:
        body = blocked_items_body(blocked)
        extra = {k: v for k, v in body.items() if k not in ('code', 'error')}
        return 409, 'frame_unavailable', body['error'], extra
    problems = settlement_problems(order)
    if problems:
        return (409, 'checkout_changed',
                'Your checkout changed (%s). Please review it and try again.'
                % '; '.join(problems))
    try:
        coupon_rules.recheck_order_coupon(order)
    except coupon_rules.CouponRuleError as exc:
        return 409, exc.code, exc.message
    return None


# ── Settlement ────────────────────────────────────────────────────────────────

SettleResult = namedtuple('SettleResult', 'outcome http_status body order retryable')
# outcome: 'paid' (newly paid), 'already_paid', 'review', 'duplicate', 'rejected', 'not_found'


def _result(outcome, http_status, body, order=None, retryable=False):
    return SettleResult(outcome, http_status, body, order, retryable)


def _review_body(order, note, **extra):
    body = {
        'success': False,
        'payment_received': True,
        'needs_review': True,
        'order_number': order.order_number,
        'error': ('Your payment was received, but we need to check your order '
                  'before it can be confirmed. Please do not pay again; contact '
                  'support with order number %s.' % order.order_number),
    }
    body.update(extra)
    return body


def settlement_problems(order):
    """Reasons this order must not be marked PAID as if nothing happened.
    Empty list = safe to mark PAID."""
    problems = []
    if order.order_status == 'CANCELED':
        problems.append('order was cancelled before the payment was confirmed')
    if not CompleteSet.objects.filter(order_id=order.pk).exists():
        problems.append('order has no items attached')
    # Re-derive the total from the attached items and compare it with the
    # total the customer was shown and PayPal was asked to charge (P0-2).
    if not problems:
        country = normalize_country(order.address.country if order.address_id else '')
        if country is None:
            problems.append('shipping country is not supported')
        else:
            try:
                fresh = OrderService.compute_checkout_totals(
                    order, country, order.shipping_company)
            except Exception as exc:  # LensNotOffered, bad data, ...
                logger.exception('Could not recompute totals for order %s', order.order_number)
                problems.append('could not recompute the order total (%s)' % type(exc).__name__)
            else:
                if fresh['total_amount'] != order.total_amount:
                    problems.append(
                        'order total changed since checkout (frozen %s, recomputed %s)'
                        % (order.total_amount, fresh['total_amount']))
    return problems


def _alert_staff(order, paypal_order_id, problems, source, provider='PayPal'):
    logger.error(
        'PAYMENT NEEDS REVIEW: order %s (id %s) %s order %s via %s: %s',
        order.order_number, order.pk, provider, paypal_order_id, source, '; '.join(problems))
    order_number, order_pk = order.order_number, order.pk

    def send():
        try:
            from django.core.mail import mail_admins
            mail_admins(
                'ELW: captured %s payment needs review (%s)' % (provider, order_number),
                'Order %s (id %s) has a captured %s payment (%s order %s) but '
                'cannot be marked paid: %s.\n\nShip it by hand or refund in %s, '
                'then clear the "needs review" flag in the admin.'
                % (order_number, order_pk, provider, provider, paypal_order_id,
                   '; '.join(problems), provider),
                fail_silently=True)
        except Exception:  # alerting must never break settlement
            logger.exception('Could not email admins about order %s', order_number)
    # Mail only once the review record is really committed.
    transaction.on_commit(send)


def alert_unmatched_payment_event(event_id, paypal_order_id, capture_id, reference, reason):
    """Staff e-mail for a signature-verified completion event that cannot safely be tied to
    an order (no binding, unknown order, wrong merchant, contradictory binding, terminal or
    unfamiliar provider state, ...). Nothing is marked paid.

    There may be no local record of such an event, so the e-mail is the only hand-off and it
    is sent synchronously with errors raised. Returns True when staff were notified (now, or
    by an earlier delivery of the same event: deduplicated for 7 days so redeliveries do not
    flood), False when they could NOT be notified (no recipients / delivery failed): the
    dedupe reservation is then released and the webhook answers 503 so PayPal redelivers."""
    import hashlib
    from django.conf import settings
    from django.core.cache import cache
    from django.core.mail import mail_admins
    fields = [str(v or '-') for v in (event_id, paypal_order_id, capture_id, reference, reason)]
    logger.error('UNMATCHED PAYPAL PAYMENT EVENT: event %s, PayPal order %s, capture %s, '
                 'reported reference %s: %s', *fields)
    if not getattr(settings, 'ADMINS', None):
        logger.critical('UNMATCHED PAYPAL PAYMENT EVENT cannot be e-mailed: no staff '
                        'recipients configured (ADMIN_ALERT_EMAILS)')
        return False
    key = 'paypal-unmatched-' + hashlib.sha256('|'.join(fields).encode()).hexdigest()
    reserved = False
    try:
        if not cache.add(key, 1, 7 * 24 * 3600):
            return True                 # already delivered for this very event
        reserved = True
    except Exception:       # a broken cache must not suppress the alert
        logger.exception('Could not deduplicate unmatched PayPal alert')
    try:
        mail_admins(
            'ELW: PayPal payment event needs investigation (%s)' % fields[2],
            'PayPal reported a completed capture that could not be tied to an order, so '
            'NO order was marked paid.\n\nWebhook event: %s\nPayPal order: %s\n'
            'Capture: %s\nReported order reference: %s\nReason: %s\n\n'
            'Check PayPal activity: refund the customer or settle the order by hand.'
            % tuple(fields), fail_silently=False)
    except Exception:
        logger.exception('Could not email admins about PayPal event %s', fields[0])
        if reserved:
            try:
                cache.delete(key)
            except Exception:
                logger.exception('Could not release unmatched PayPal alert reservation')
        return False
    return True


def _alert_unresolved(order, why):
    """Staff e-mail for an attempt that is unresolved but has NO payment
    evidence: explicitly not a captured payment (no shipping, no refund yet)."""
    logger.error('UNRESOLVED PAYPAL ATTEMPT: order %s (id %s): %s',
                 order.order_number, order.pk, why)
    order_number, order_pk, ppid = order.order_number, order.pk, order.paypal_order_id or '-'

    def send():
        try:
            from django.core.mail import mail_admins
            mail_admins(
                'ELW: unresolved PayPal payment attempt (%s)' % order_number,
                'Order %s (id %s, PayPal order %s) has a PayPal payment attempt that is still '
                'unresolved: %s.\n\nNo captured payment is recorded. Do NOT ship or refund '
                'yet. Check PayPal activity for this order; if money was taken, '
                'reconcile_paypal_orders records it once PayPal shows the capture. Release the '
                'items from the admin only after confirming nothing was charged, then clear '
                '"needs review".' % (order_number, order_pk, ppid, why),
                fail_silently=True)
        except Exception:
            logger.exception('Could not email admins about order %s', order_number)
    transaction.on_commit(send)


def _recorded_capture_ids(paypal_order_id):
    """Every capture id already recorded for this PayPal order."""
    ids = set()
    for payment in OrderPayment.objects.filter(gateway_transaction_id=paypal_order_id):
        ids.add(payment.transaction_id)
        evidence = payment.payment_response if isinstance(payment.payment_response, dict) else {}
        listed = evidence.get('capture_ids')
        if isinstance(listed, list):
            ids.update(str(c) for c in listed)
    return ids


def capture_accounted(paypal_order_id, capture_id):
    """True when this capture id is recorded locally (a webhook for it may then be acknowledged)."""
    return bool(capture_id) and capture_id in _recorded_capture_ids(paypal_order_id)


def _needs_provider_check(order, paypal_order_id, capture_id=None):
    """False when the answer is already known locally (so PayPal is not asked)."""
    if capture_id and OrderPayment.objects.filter(
            gateway_transaction_id=paypal_order_id).exists() \
            and capture_id not in _recorded_capture_ids(paypal_order_id):
        return True     # a capture we have never seen under an order we know
    if OrderPayment.objects.filter(
            order=order, gateway_transaction_id=paypal_order_id).exists():
        return False
    if OrderPayment.objects.filter(gateway_transaction_id=paypal_order_id).exists():
        return False
    if order.payment_status == 'PAID' and not OrderPayment.objects.filter(order=order).exists():
        return False
    return True


def provider_order_ids(order):
    """Every PayPal order id known to belong to this order: the attached one first,
    then each distinct PayPal order id of a payment recorded for it (a second PayPal
    order captured for the same order is recorded under its own id)."""
    ids = [order.paypal_order_id] if order.paypal_order_id else []
    recorded = (OrderPayment.objects.filter(order=order, payment_gateway='paypal')
                .exclude(gateway_transaction_id__isnull=True).exclude(gateway_transaction_id='')
                .order_by('gateway_transaction_id')
                .values_list('gateway_transaction_id', flat=True).distinct())
    for pid in recorded:
        if pid not in ids:
            ids.append(pid)
    return ids


def unrecorded_completed_captures(order, paypal_order=None, paypal_order_id=None):
    """Completed capture ids PayPal lists under one of this order's PayPal orders
    (default: the attached one) that we have no OrderPayment for (None when PayPal
    could not be asked). Used by reconciliation to catch an additional capture
    whose webhook was lost."""
    paypal_order_id = paypal_order_id or order.paypal_order_id
    if not paypal_order_id:
        return []
    if paypal_order is None:
        paypal_order = _fetch_paypal_order(paypal_order_id)
    if paypal_order is None:
        return None
    report = examine_purchase_unit(
        paypal_order, order.total_amount, order.order_number, paypal_order_id,
        require_binding=True, strict=order.paypal_checkout_version == CHECKOUT_VERSION)
    if report.shape_error or report.ownership_error:
        return []
    captures = report.unit.get('payments')
    captures = captures.get('captures') if isinstance(captures, dict) else None
    if not isinstance(captures, list):
        return []
    known = _recorded_capture_ids(paypal_order_id)
    return [c['id'] for c in captures
            if isinstance(c, dict) and c.get('status') == 'COMPLETED'
            and isinstance(c.get('id'), str) and c['id'] not in known]


def _record_additional_capture(order, paypal_order_id, capture_id, fetched, source):
    """A capture id not seen before arrived for a PayPal order that already has a
    recorded payment (webhook). Verify it with PayPal, record the extra money
    and send the order to staff as a duplicate; never ignore it, never re-pay."""
    if fetched is None:
        return _result('rejected', 400, {'error': 'Could not verify payment with PayPal'},
                       order, retryable=True)
    report = examine_purchase_unit(
        fetched, order.total_amount, order.order_number, paypal_order_id,
        require_binding=True, strict=order.paypal_checkout_version == CHECKOUT_VERSION)
    if report.shape_error or report.ownership_error:
        return _result('rejected', 400,
                       {'error': report.shape_error or report.ownership_error}, order)
    found = None
    captures = (report.unit.get('payments') or {}).get('captures') \
        if isinstance(report.unit.get('payments'), dict) else None
    for capture in captures if isinstance(captures, list) else []:
        if isinstance(capture, dict) and capture.get('id') == capture_id:
            found = capture
    status = found.get('status') if found is not None else None
    if status != 'COMPLETED':
        status_text = status if isinstance(status, str) and status else 'UNKNOWN'
        if found is not None and status_text in CAPTURE_TERMINAL_STATUSES:
            # Terminal at PayPal (refunded/declined/...): retrying cannot change it. Not a
            # retry: acknowledged, and the webhook raises the staff alert for a rejection.
            logger.error('Additional capture %s of PayPal order %s ended as %s',
                         capture_id, paypal_order_id, status_text)
            return _result('rejected', 400, {
                'error': 'Additional PayPal capture %s ended without a completed payment '
                         '(status %s)' % (capture_id, status_text)}, order)
        if found is not None and status_text not in CAPTURE_TEMPORARY_STATUSES:
            logger.error('Additional capture %s of PayPal order %s has unrecognised status %s',
                         capture_id, paypal_order_id, status_text)
            return _result('rejected', 400, {
                'error': 'Additional PayPal capture %s is in an unrecognised status (%s)'
                         % (capture_id, status_text)}, order)
        # Missing from the lookup or PENDING: the webhook is signature-verified, so PayPal
        # itself says this capture completed; the lookup just does not show it (yet).
        # Answer "retry later" (webhook -> 503) instead of acknowledging and losing money;
        # reconcile_paypal_orders also re-checks recently paid orders.
        logger.warning('Capture %s for PayPal order %s not (yet) completed in the PayPal lookup; '
                       'will retry', capture_id, paypal_order_id)
        return _result('rejected', 400, {'error': 'Capture not visible at PayPal yet'},
                       order, retryable=True)
    amount_info = found.get('amount')
    amount = parse_money(amount_info.get('value')) if isinstance(amount_info, dict) else None
    currency = amount_info.get('currency_code') if isinstance(amount_info, dict) else None
    if amount is None or not isinstance(currency, str):
        logger.error('Capture %s for PayPal order %s is not a completed capture on PayPal',
                     capture_id, paypal_order_id)
        return _result('rejected', 400, {'error': 'Capture not completed'}, order)
    evidence = {
        'source': source, 'verified_by': 'paypal-api', 'paypal_order_id': paypal_order_id,
        'capture_id': capture_id, 'capture_ids': [capture_id],
        'captures': [{'id': capture_id, 'amount': str(amount), 'currency': currency}],
        'amount': str(amount),
        'currency': currency, 'additional_capture': True,
        'expected_amount': str(expected_amount(order.total_amount)), 'bound_to_order': report.bound,
    }
    try:
        with transaction.atomic():
            payment = OrderPayment.objects.create(
                transaction_id=capture_id, order=order, customer=order.customer,
                payment_gateway='paypal', transaction_amount=amount, currency=currency[:10],
                gateway_transaction_id=paypal_order_id, payment_response=evidence,
                transaction_status='completed')
    except IntegrityError:
        return _result('already_paid', 200, {'success': True, 'order_number': order.order_number},
                       order)
    reasons = [('duplicate_payment',
                'an additional capture (%s, %s %s) was recorded for PayPal order %s that '
                'already had a payment' % (capture_id, amount, currency, paypal_order_id))]
    _mark_review(order, payment, evidence, reasons, append=True)
    _alert_staff(order, paypal_order_id, [t for _, t in reasons], source)
    order.refresh_from_db()
    return _result('duplicate', 202, _review_body(
        order, order.review_note, duplicate_payment=True), order)


def settle_order_payment(order_filter, paypal_order_id, *, payment_response=None,
                         require_binding=None, source='browser', capture_id=None):
    """
    Apply a PayPal payment to the order selected by ``order_filter`` (a dict of
    OrderInfo lookups that also encodes ownership, e.g. ``{'pk': 1,
    'customer': user}``). Idempotent: confirming the same payment twice returns
    ``already_paid``. Never loses captured money (see module docstring):

    * exact USD payment, order still shippable      -> PAID
    * money captured but wrong amount / currency / extra captures / coupon used
      up / order no longer shippable / PayPal order differs from the attached
      one                                            -> recorded + needs_review
    * a second, different captured payment for an order that already has one
                                                     -> recorded, flagged, NOT re-paid
    PayPal is asked outside the row lock; everything is re-checked under it.
    """
    from . import views as order_views  # _detach_paid_order_address

    order0 = OrderInfo.objects.filter(**order_filter).first()
    if order0 is None:
        return _result('not_found', 404, {'error': 'Order not found'})
    fetched, fetched_tried = None, False
    if _needs_provider_check(order0, paypal_order_id, capture_id):
        fetched, fetched_tried = _fetch_paypal_order(paypal_order_id), True

    with transaction.atomic():
        try:
            order = OrderInfo.objects.select_for_update().get(**order_filter)
        except OrderInfo.DoesNotExist:
            return _result('not_found', 404, {'error': 'Order not found'})

        mine = OrderPayment.objects.filter(
            order=order, gateway_transaction_id=paypal_order_id).exists()
        if mine and capture_id and capture_id not in _recorded_capture_ids(paypal_order_id):
            if not fetched_tried:
                fetched, fetched_tried = _fetch_paypal_order(paypal_order_id), True
            return _record_additional_capture(
                order, paypal_order_id, capture_id, fetched, source)
        if order.payment_status == 'PAID':
            if mine:
                if order.paypal_order_id and order.paypal_order_id != paypal_order_id:
                    # A replay of the recorded DUPLICATE payment: still staff's problem.
                    return _result('duplicate', 202, _review_body(
                        order, order.review_note, duplicate_payment=True), order)
                return _result('already_paid', 200,
                               {'success': True, 'order_number': order.order_number}, order)
        if mine:
            # Recorded earlier and parked for review: say so again, don't re-verify.
            return _result('review', 202, _review_body(order, order.review_note), order)

        # A given PayPal payment can only ever settle one of our orders;
        # otherwise the same legitimate capture could be replayed.
        if OrderPayment.objects.filter(gateway_transaction_id=paypal_order_id).exists():
            return _result('rejected', 400,
                           {'error': 'This PayPal payment has already been used'}, order)

        other_payment = OrderPayment.objects.filter(order=order).exists()
        if order.payment_status == 'PAID' and not other_payment:
            return _result('rejected', 400, {'error': 'Order is already paid'}, order)
        duplicate = other_payment or order.payment_status == 'PAID'

        if not fetched_tried:       # state moved since the pre-check: ask now
            fetched, fetched_tried = _fetch_paypal_order(paypal_order_id), True
        if fetched is None:
            check = _fail(LOOKUP_FAILED, retryable=True)
        else:
            check = inspect_paypal_order(
                fetched, order.total_amount, order.order_number, require_binding,
                paypal_order_id,
                strict=order.paypal_checkout_version == CHECKOUT_VERSION)
        if not check.ok and not check.mismatch:
            if check.capture_pending:
                logger.error(
                    'PayPal capture not available/completed yet for order %s (PayPal order %s); '
                    'reconcile_paypal_orders will settle it once COMPLETED.',
                    order.order_number, paypal_order_id)
            elif check.terminal:
                logger.error(
                    'PayPal payment ended without a completed capture for order %s '
                    '(PayPal order %s): %s', order.order_number, paypal_order_id, check.error)
            if duplicate and (not check.retryable or check.capture_pending
                              or check.error != LOOKUP_FAILED):
                # Not provably a payment for this order: nothing to record, and
                # the order's own state is not disclosed to the caller.
                logger.warning(
                    'Unverifiable second PayPal payment %s offered for order %s: %s',
                    paypal_order_id, order.order_number, check.error)
                return _result('rejected', 400, {'error': 'Order is already paid'}
                               if order.payment_status == 'PAID' else {'error': check.error},
                               order, retryable=check.retryable)
            return _result('rejected', 400, {'error': check.error}, order,
                           retryable=check.retryable)

        # Everything below is real money. Record it first, whatever happens.
        evidence = {
            'source': source,
            'verified_by': 'paypal-api',
            'paypal_order_id': paypal_order_id,
            'capture_id': check.capture_id,
            'capture_ids': list(check.capture_ids),
            'captures': list(check.captures),
            'amount': str(check.amount),
            'currency': check.currency,
            'purchase_unit_amount': (str(check.purchase_unit_amount)
                                     if check.purchase_unit_amount is not None else None),
            'expected_amount': str(expected_amount(order.total_amount)),
            'bound_to_order': check.bound,
            # The browser's own copy of the payment is kept only as a
            # clearly-labelled, size-capped hint next to the verified fields.
            'client_reported': _cap_client_payload(payment_response),
        }
        try:
            with transaction.atomic():
                payment = OrderPayment.objects.create(
                    transaction_id=check.capture_id,
                    order=order,
                    customer=order.customer,
                    payment_gateway='paypal',
                    transaction_amount=check.amount,
                    currency=(check.currency or ORDER_CURRENCY)[:10],
                    payer_email=check.payer_email,
                    gateway_transaction_id=paypal_order_id,
                    payment_response=evidence,
                    transaction_status='completed',
                )
        except IntegrityError:
            return _result('rejected', 409,
                           {'error': 'This PayPal payment has already been used'}, order)

        # review reasons: (machine code, human text)
        reasons = []
        if check.mismatch:
            reasons.append(('payment_mismatch', '; '.join(check.problems)))
        if duplicate:
            reasons.append(('duplicate_payment',
                            'a different PayPal payment (%s) was captured for an order that '
                            'already has a payment' % paypal_order_id))
        attached = order.paypal_order_id
        if (not duplicate and order.paypal_attempt_id and attached
                and attached != paypal_order_id):
            reasons.append(('paypal_order_changed',
                            'paid with PayPal order %s, not the attached %s'
                            % (paypal_order_id, attached)))

        outcome = apply_settlement(
            order, payment, evidence, reasons, duplicate=duplicate, payment_type='paypal',
            provider='PayPal', provider_ref=paypal_order_id, source=source,
            paypal_order_id=paypal_order_id)
        if outcome == 'duplicate':
            note = '; '.join('[%s] %s' % r for r in reasons)
            return _result('duplicate', 202, _review_body(
                order, note, duplicate_payment=True), order)
        if outcome == 'review':
            return _result('review', 202, _review_body(order, order.review_note), order)
        return _result('paid', 200,
                       {'success': True, 'order_number': order.order_number}, order)


def apply_settlement(order, payment, evidence, reasons, *, duplicate, payment_type, provider,
                     provider_ref, source, paypal_order_id=None):
    """Gateway-neutral decision for a payment that is ALREADY recorded (``payment`` row exists,
    money is real) against the locked ``order``. ``reasons`` is a list of (code, text) already
    found by the caller (amount / currency / terminal mismatch, ...). Returns the outcome:

    * 'duplicate': the order already had a payment -> flagged for review, NOT re-paid;
    * 'review'   : a reason, an integrity problem (settlement_problems) or an exhausted coupon
                   -> order parked as needs_review, staff alerted;
    * 'paid'     : exactly what was expected and the order is still shippable -> PAID
                   (coupon use counted, ship-to address frozen).
    ``order`` is refreshed from the database before returning. Call inside the transaction
    that holds the OrderInfo row lock; finalize_paid_order() runs after commit, by the caller.
    Used by the PayPal settlement and by Order.oceanpayment.service.
    """
    from . import views as order_views  # _detach_paid_order_address (circular import)
    reasons = list(reasons)
    if duplicate:
        _mark_review(order, payment, evidence, reasons, append=True, payment_type=payment_type)
        _alert_staff(order, provider_ref, [t for _, t in reasons], source, provider=provider)
        order.refresh_from_db()
        return 'duplicate'

    problems = settlement_problems(order)
    reasons.extend(('order_integrity', text) for text in problems)
    if not reasons:
        # The one place a coupon use is counted: this order is about to be
        # PAID. If the code's limit was taken by another paid order in the
        # meantime, the payment still stands but staff must look at it.
        coupon_problem = coupon_rules.claim_for_paid_order(order)
        if coupon_problem:
            reasons.append(('coupon_exhausted', coupon_problem))
    if reasons:
        _mark_review(order, payment, evidence, reasons, paypal_order_id=paypal_order_id,
                     payment_type=payment_type)
        order.refresh_from_db()
        _alert_staff(order, provider_ref, [t for _, t in reasons], source, provider=provider)
        return 'review'

    # Freeze the ship-to address before the saved row can be edited. A v2
    # order already carries an unowned snapshot (returned as-is); a legacy
    # one still points at the saved row and is copied here.
    frozen_address = order_views._detach_paid_order_address(order.address)
    updates = dict(payment_status='PAID', payment_type=payment_type,
                   address=frozen_address, needs_review=False)
    if paypal_order_id:
        updates['paypal_order_id'] = paypal_order_id
    OrderInfo.objects.filter(pk=order.pk).update(**updates)
    order.refresh_from_db()
    return 'paid'


def _mark_review(order, payment, evidence, reasons, append=False, paypal_order_id=None,
                 payment_type='paypal'):
    """Park the order for staff and put the structured reasons on the payment."""
    note = '; '.join('[%s] %s' % r for r in reasons)
    if append and order.review_note:
        note = (order.review_note + ' | ' + note)
    updates = dict(needs_review=True, review_note=note[:1000])
    if not append:
        updates.update(payment_status='PROCESSING', payment_type=payment_type)
        if paypal_order_id and not order.paypal_order_id:
            updates['paypal_order_id'] = paypal_order_id
    OrderInfo.objects.filter(pk=order.pk).update(**updates)
    evidence = dict(evidence, review={'codes': [c for c, _ in reasons],
                                      'notes': [t for _, t in reasons]})
    OrderPayment.objects.filter(pk=payment.pk).update(payment_response=evidence)


def _cap_client_payload(payload, limit=4000):
    """The browser-reported payment JSON, truncated so a client cannot park
    megabytes in the payments table."""
    import json
    try:
        text = json.dumps(payload or {}, default=str)
    except (TypeError, ValueError):
        return {}
    if len(text) > limit:
        return {'truncated': True}
    return payload or {}


def finalize_paid_order(order):
    """Post-commit side effects of a newly paid order: take the items out of
    every cart and send the confirmation e-mail (a mail failure never breaks
    anything). Returns (email_sent, email_error)."""
    from Customer.models import ShoppingCart as ShoppingCartModel
    paid_set_ids = list(CompleteSet.objects.filter(order=order).values_list('id', flat=True))
    if paid_set_ids:
        for cart in ShoppingCartModel.objects.filter(
                eyeglasses_set__id__in=paid_set_ids).distinct():
            cart.eyeglasses_set.remove(*paid_set_ids)
    try:
        order.refresh_from_db()
        from Order.email_service import send_order_confirmation
        send_order_confirmation(order)
        return True, None
    except Exception as exc:
        logger.exception(
            'Failed to send order confirmation email for order %s', order.order_number)
        return False, 'The confirmation e-mail could not be sent.'
