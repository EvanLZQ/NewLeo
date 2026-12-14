"""PayPal verification and order settlement.

Everything that decides "this PayPal payment pays for that order" lives here so
the browser confirm endpoints, the PayPal webhook and the
``reconcile_paypal_orders`` command all apply the SAME rules:

* the PayPal order is always fetched from PayPal itself (the browser is never
  trusted for amount, status or currency);
* the capture must be COMPLETED (a PENDING capture is not money yet);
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
from django.db import transaction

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

# PayPal order statuses (Orders v2) that mean "no money has moved yet and the
# buyer has not approved": cancelling our order is safe.
PAYPAL_SAFE_TO_CANCEL = {'CREATED', 'SAVED', 'VOIDED'}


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
        return resp.json()
    except Exception:
        logger.exception('Failed to verify PayPal order %s', paypal_order_id)
        return None


# ── Verification ──────────────────────────────────────────────────────────────

Verification = namedtuple(
    'Verification',
    'ok error capture_id amount payer_email bound capture_pending retryable')


def _fail(error, **extra):
    base = dict(ok=False, error=error, capture_id=None, amount=None, payer_email='',
                bound=False, capture_pending=False, retryable=False)
    base.update(extra)
    return Verification(**base)


def inspect_paypal_order(paypal_order, expected_minimum_total,
                         order_number=None, require_binding=None):
    """Judge an already-fetched PayPal order. Pure: no I/O."""
    if require_binding is None:
        require_binding = settings.PAYPAL_REQUIRE_ORDER_BINDING

    if paypal_order.get('status') != 'COMPLETED':
        return _fail('PayPal payment not completed')

    try:
        unit = paypal_order['purchase_units'][0]
        captures = unit['payments']['captures']
        if not captures:
            raise IndexError('no captures')
    except (KeyError, IndexError, TypeError):
        return _fail('Unexpected PayPal response shape')

    # Optional: pin the payee to our own PayPal merchant account.
    merchant_id = settings.PAYPAL_MERCHANT_ID
    if merchant_id and (unit.get('payee') or {}).get('merchant_id') != merchant_id:
        return _fail('PayPal payment was not made to this store')

    # Bind the PayPal order to OUR order.
    bound = False
    if order_number:
        tags = [v for v in (unit.get('custom_id'), unit.get('invoice_id')) if v]
        if tags:
            if any(tag != order_number for tag in tags):
                return _fail('PayPal payment belongs to a different order')
            bound = True
        elif require_binding:
            return _fail('PayPal payment is not linked to this order')
        else:
            logger.warning(
                'Accepting unbound PayPal order for %s (pre-binding frontend bundle)',
                order_number)

    completed = []
    other_statuses = []
    try:
        for capture in captures:
            if capture.get('status') != 'COMPLETED':
                other_statuses.append(capture.get('status') or 'UNKNOWN')
                continue
            amount = Decimal(capture['amount']['value'])
            currency = capture['amount']['currency_code']
            capture_id = capture['id']
            # The PayPal order is created in the browser, so the same number
            # in a cheaper currency must not pass. Every order is priced in USD.
            if currency != ORDER_CURRENCY:
                return _fail('Captured currency does not match the order currency')
            completed.append((capture_id, amount))
    except (KeyError, InvalidOperation, TypeError, AttributeError):
        return _fail('Unexpected PayPal response shape')

    if not completed:
        return _fail(
            'PayPal capture is not completed yet (status %s)' % ', '.join(other_statuses),
            bound=bound, capture_pending=True)

    captured_amount = sum((amount for _, amount in completed), Decimal('0'))
    if captured_amount < Decimal(str(expected_minimum_total)):
        return _fail('Captured amount is less than the order total')

    payer_email = (paypal_order.get('payer') or {}).get('email_address', '')
    return Verification(ok=True, error=None, capture_id=completed[0][0],
                        amount=captured_amount, payer_email=payer_email, bound=bound,
                        capture_pending=False, retryable=False)


def verify_paypal_payment(paypal_order_id, expected_minimum_total,
                          order_number=None, require_binding=None):
    paypal_order = _fetch_paypal_order(paypal_order_id)
    if paypal_order is None:
        return _fail('Could not verify payment with PayPal', retryable=True)
    return inspect_paypal_order(
        paypal_order, expected_minimum_total, order_number, require_binding)


def _verify_and_extract_capture(paypal_order_id, expected_minimum_total,
                                order_number=None, require_binding=None):
    """
    Back-compat wrapper: (capture_id, captured_amount, payer_email) on success,
    (None, None, error_message) on failure. Checks "captured >= our total"
    rather than an exact match, so an overpaying customer isn't rejected; this
    only closes the "pay nothing / pay a low amount" hole.
    """
    result = verify_paypal_payment(
        paypal_order_id, expected_minimum_total, order_number, require_binding)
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


def payment_in_flight(order):
    """
    True when cancelling/detaching this unpaid order could strand real money:
    a payment is recorded, or PayPal says the buyer approved/captured the
    PayPal order we know about. A PayPal lookup failure counts as in flight
    (fail closed: never discard an order we cannot prove is unpaid).
    """
    if OrderPayment.objects.filter(order=order).exists():
        return True
    if not order.paypal_order_id:
        return False
    paypal_order = _fetch_paypal_order(order.paypal_order_id)
    if paypal_order is None:
        return True
    return paypal_order.get('status') not in PAYPAL_SAFE_TO_CANCEL


# ── Settlement ────────────────────────────────────────────────────────────────

SettleResult = namedtuple('SettleResult', 'outcome http_status body order retryable')
# outcome: 'paid' (newly paid), 'already_paid', 'review', 'rejected', 'not_found'


def _result(outcome, http_status, body, order=None, retryable=False):
    return SettleResult(outcome, http_status, body, order, retryable)


def _review_body(order, note):
    return {
        'success': False,
        'payment_received': True,
        'needs_review': True,
        'order_number': order.order_number,
        'error': ('Your payment was received, but we need to check your order '
                  'before it can be confirmed. Please do not pay again; contact '
                  'support with order number %s.' % order.order_number),
    }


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


def _alert_staff(order, paypal_order_id, problems, source):
    logger.error(
        'PAYMENT NEEDS REVIEW: order %s (id %s) PayPal order %s via %s: %s',
        order.order_number, order.pk, paypal_order_id, source, '; '.join(problems))
    try:
        from django.core.mail import mail_admins
        mail_admins(
            'ELW: captured PayPal payment needs review (%s)' % order.order_number,
            'Order %s (id %s) has a captured PayPal payment (PayPal order %s) but '
            'cannot be marked paid: %s.\n\nShip it by hand or refund in PayPal, '
            'then clear the "needs review" flag in the admin.'
            % (order.order_number, order.pk, paypal_order_id, '; '.join(problems)),
            fail_silently=True)
    except Exception:  # alerting must never break settlement
        logger.exception('Could not email admins about order %s', order.order_number)


def settle_order_payment(order_filter, paypal_order_id, *, payment_response=None,
                         require_binding=None, source='browser'):
    """
    Apply a PayPal payment to the order selected by ``order_filter`` (a dict of
    OrderInfo lookups that also encodes ownership, e.g. ``{'pk': 1,
    'customer': user}``). Idempotent: confirming the same payment twice returns
    ``already_paid``. Never loses captured money (see module docstring).
    """
    from . import views as order_views  # _detach_paid_order_address

    with transaction.atomic():
        try:
            order = OrderInfo.objects.select_for_update().get(**order_filter)
        except OrderInfo.DoesNotExist:
            return _result('not_found', 404, {'error': 'Order not found'})

        mine = OrderPayment.objects.filter(
            order=order, gateway_transaction_id=paypal_order_id).exists()
        if order.payment_status == 'PAID':
            if mine:
                return _result('already_paid', 200,
                               {'success': True, 'order_number': order.order_number}, order)
            return _result('rejected', 400, {'error': 'Order is already paid'}, order)
        if mine:
            # Recorded earlier and parked for review: say so again, don't re-verify.
            return _result('review', 202, _review_body(order, order.review_note), order)

        # A given PayPal payment can only ever settle one of our orders;
        # otherwise the same legitimate capture could be replayed.
        if OrderPayment.objects.filter(gateway_transaction_id=paypal_order_id).exists():
            return _result('rejected', 400,
                           {'error': 'This PayPal payment has already been used'}, order)

        check = verify_paypal_payment(
            paypal_order_id, order.total_amount, order.order_number, require_binding)
        if not check.ok:
            if check.capture_pending:
                logger.error(
                    'PayPal capture still PENDING for order %s (PayPal order %s); '
                    'reconcile_paypal_orders will settle it once COMPLETED.',
                    order.order_number, paypal_order_id)
            return _result('rejected', 400, {'error': check.error}, order,
                           retryable=check.retryable)

        # Everything below is real money. Record it first, whatever happens.
        OrderPayment.objects.create(
            transaction_id=check.capture_id,
            order=order,
            customer=order.customer,
            payment_gateway='paypal',
            transaction_amount=str(check.amount),
            payer_email=check.payer_email,
            gateway_transaction_id=paypal_order_id,
            # The browser's own copy of the payment is kept only as a
            # clearly-labelled, size-capped hint next to the verified fields.
            payment_response={
                'source': source,
                'verified_by': 'paypal-api',
                'capture_id': check.capture_id,
                'amount': str(check.amount),
                'bound_to_order': check.bound,
                'client_reported': _cap_client_payload(payment_response),
            },
            transaction_status='completed',
        )

        problems = settlement_problems(order)
        if not problems:
            # The one place a coupon use is counted: this order is about to be
            # PAID. If the code's limit was taken by another paid order in the
            # meantime, the payment still stands but staff must look at it.
            coupon_problem = coupon_rules.claim_for_paid_order(order)
            if coupon_problem:
                problems.append(coupon_problem)
        if problems:
            OrderInfo.objects.filter(pk=order.pk).update(
                payment_status='PROCESSING',
                payment_type='paypal',
                paypal_order_id=paypal_order_id,
                needs_review=True,
                review_note='; '.join(problems)[:1000],
            )
            order.refresh_from_db()
            _alert_staff(order, paypal_order_id, problems, source)
            return _result('review', 202, _review_body(order, order.review_note), order)

        # Freeze the ship-to address before the saved row can be edited.
        # customer=None keeps the copy out of the address book.
        frozen_address = order_views._detach_paid_order_address(order.address)
        OrderInfo.objects.filter(pk=order.pk).update(
            payment_status='PAID',
            payment_type='paypal',
            address=frozen_address,
            paypal_order_id=paypal_order_id,
            needs_review=False,
        )
        order.refresh_from_db()
        return _result('paid', 200,
                       {'success': True, 'order_number': order.order_number}, order)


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
