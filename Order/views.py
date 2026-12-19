import uuid
import datetime
import logging
from Leoptique.client_ip import get_client_ip
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.shortcuts import redirect
from rest_framework.response import Response
from django.http import JsonResponse
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.authentication import SessionAuthentication
from rest_framework import status
from Customer.account_guard import guard_expected_account

from .models import *
from .serializer import CompleteSetSerializer, OrderSerializer, CompleteSetObjectSerializer
from .ownership import (
    caller_owns_complete_set, get_owned_complete_set, lock_owned_complete_set, owned_complete_sets,
    stamp_new_complete_set,
)
from .service.order_service import (
    OrderService, get_complete_set_line_items, money,
    bogo_discount_for_sets, bogo_free_item_ids, normalize_country,
)
from lens_workflow.pricing import LensNotOffered
from Leoptique.throttles import (
    CompleteSetCreateThrottle, CouponBurstThrottle, CouponDayThrottle, CreatePendingThrottle,
    GuardedCreatePendingThrottle, GuardedPaypalAttemptThrottle, PaypalAttemptThrottle)

AUTH_CLASSES = [SessionAuthentication]


def _reprice_linked_sets(complete_set_ids):
    """Recompute each pair from the price table before the order total is
    frozen. Returning a Response rolls the checkout transaction back."""
    try:
        for complete_set in CompleteSet.objects.filter(id__in=list(complete_set_ids)):
            complete_set.save()
    except LensNotOffered as exc:
        transaction.set_rollback(True)
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return None


# ── Helpers ──────────────────────────────────────────────────────────────────

def _frame_unavailable_response(complete_sets):
    """#5: refuse a checkout that holds a pair whose frame is offline or sold
    out. Rolls the surrounding transaction back (the earlier "cancel previous
    pending order" step included), so a refused checkout leaves the
    shopper's previous pending order alone. Not applied at payment
    confirmation: money may already be captured."""
    from Product.availability import blocked_items, blocked_items_body
    blocked = blocked_items(complete_sets)
    if not blocked:
        return None
    transaction.set_rollback(True)
    return Response(blocked_items_body(blocked), status=status.HTTP_409_CONFLICT)


def _log_blocked_frames_after_payment(order):
    """Payment already captured: never refuse, but tell ops (they can refund
    or restock)."""
    try:
        from Product.availability import blocked_items
        blocked = blocked_items(order.completeset_set.select_related('frame'))
        if blocked:
            logging.getLogger('elw.errors').error(
                'Order %s was paid with frames that are no longer sellable: %s',
                order.order_number, blocked)
    except Exception:  # never break a paid confirmation
        logging.getLogger('elw.errors').exception('blocked-frame log failed')


def _caller_owns_complete_set(request, set_id):
    """Signed-in owner, or this guest session; never "anything unordered".
    See Order/ownership.py. Callers answer 404 when this is False."""
    return caller_owns_complete_set(request, set_id)


def save_new_order(order, attempts=5):
    """Save a new OrderInfo with a fresh order number. The number is random
    (6 hex digits per day); the database now enforces uniqueness, so on the
    (rare) collision draw another one. Each try runs in its own savepoint so
    the surrounding checkout transaction survives a failed INSERT."""
    from django.db import IntegrityError
    for attempt in range(attempts):
        order.order_number = generate_order_number()
        try:
            with transaction.atomic():
                order.save()
            return order
        except IntegrityError:
            order.pk = None
            order._state.adding = True
            if attempt == attempts - 1:
                raise
    return order


def generate_order_number():
    """Produce a unique order number like ELW-20260226-A3F7B1."""
    today = datetime.datetime.now().strftime('%Y%m%d')
    suffix = uuid.uuid4().hex[:6].upper()
    return f"ELW-{today}-{suffix}"


# An UNPAID order left untouched this long is treated as abandoned and
# eligible for automatic cleanup (see _cancel_orders / Step 0b below).
PENDING_ORDER_EXPIRY = datetime.timedelta(minutes=30)


class HeldOrders(list):
    """ids of the orders _cancel_orders refused to cancel; ``reasons`` maps each
    id to why (FOREIGN or a payments.cancellation_block_reason code)."""

    def __init__(self, *args):
        super().__init__(*args)
        self.reasons = {}
        self.owners = {}     # id -> (customer_id, order_number), read under the lock


def _cancel_orders(queryset, allowed_customers=None):
    """
    Cancel a queryset of UNPAID OrderInfo rows WITHOUT deleting them: detach
    their CompleteSet items (order=None, freeing them to be re-added to a
    cart or a new order) and mark order_status='CANCELED'. The row itself
    stays — deleting it is what used to make a customer's own "My Orders"
    list show a real order that 404'd the instant they clicked into it,
    because some unrelated, later checkout attempt had silently erased it.
    payment_status stays 'UNPAID' (that part remains true); order_status is
    what communicates "this attempt is over."

    THE single cancellation policy: every cancel path (replacement checkout,
    explicit cancel, cart edit, prescription edit, stale cleanup command) ends
    here. An order is cancelled only when payments.cancellation_block_reason
    says it provably never entered a payment attempt: no marker
    (paypal_attempt_id), no PayPal id, no payment record, no review flag, and
    created under the attempt protocol (legacy / unclassified orders are
    protected too). The decision is LOCAL and taken under the order row lock,
    never from a PayPal status read beforehand (the buyer can approve in
    another window at any moment). Protected orders are left untouched and
    their ids returned (a HeldOrders), so the caller answers "payment in
    progress" instead of pretending the items are free.

    ``allowed_customers`` (a set of customer ids; None stands for a guest order)
    scopes WHOSE orders this call may cancel. Orders outside it are never
    touched and come back in the returned list, so the caller refuses instead
    of releasing someone else's checkout. The check runs under the row lock
    (an order can be assigned to an account between selection and lock).
    None (the default) means no scoping: staff command, prescription edits.
    """
    ids = list(queryset.values_list('pk', flat=True))
    held = HeldOrders()
    if not ids:
        return held
    safe = []
    with transaction.atomic():
        # Order rows first, in id order (registering an attempt, attaching a
        # PayPal id and settling a payment take the same lock).
        for order in (OrderInfo.objects.select_for_update()
                      .filter(pk__in=ids).order_by('pk')):
            if order.order_status == 'CANCELED' and order.payment_status == 'UNPAID':
                continue   # someone else already cancelled it: nothing to do
            if (allowed_customers is not None
                    and order.customer_id not in allowed_customers):
                reason = 'FOREIGN'
            else:
                reason = payments.cancellation_block_reason(order)
            if reason:
                held.append(order.pk)
                held.reasons[order.pk] = reason
                held.owners[order.pk] = (order.customer_id, order.order_number)
            else:
                safe.append(order.pk)
        if safe:
            # Then the affected pair rows, both in id order; the requested
            # pairs are locked after this in the same order, so overlapping
            # requests queue instead of crossing.
            list(CompleteSet.objects.select_for_update()
                 .filter(order_id__in=safe).order_by('pk')
                 .values_list('pk', flat=True))
            CompleteSet.objects.filter(order_id__in=safe).update(order=None)
            OrderInfo.objects.filter(
                pk__in=safe, payment_status='UNPAID').update(order_status='CANCELED')
    if held:
        logging.getLogger(__name__).warning(
            'Not cancelling orders %s: payment attempt/payment protected (%s)',
            list(held), held.reasons)
    return held


PAYMENT_IN_PROGRESS = {
    'error': ('A payment for this order is still being processed. Please wait a '
              'minute and check your email before trying again. Do not pay twice.'),
    'code': 'payment_in_progress',
}

def _payment_in_progress_response(held=None, allowed_customers=None):
    """409 payment_in_progress. When the caller is allowed to see the held
    order (its customer is in ``allowed_customers``), the body also says which
    order it is and that paying again is not the way out; another customer's
    order number is never revealed."""
    body = dict(PAYMENT_IN_PROGRESS)
    owners = getattr(held, 'owners', {})
    if held and allowed_customers is not None:
        # (read from what _cancel_orders saw under the lock: no query here, so
        # this is safe after the caller marked its transaction for rollback)
        for pk in sorted(held):
            customer_id, order_number = owners.get(pk, (None, None))
            if order_number and customer_id in allowed_customers:
                reason = held.reasons.get(pk)
                body.update({
                    'order_number': order_number,
                    'payment_state': ('received' if reason in ('PAID', 'PAYMENT_RECORDED')
                                      else 'unresolved'),
                    'can_retry_payment': False,
                })
                break
    return Response(body, status=status.HTTP_409_CONFLICT)


CHECKOUT_UPDATE_REQUIRED = {
    'code': 'checkout_update_required',
    'error': 'Please refresh checkout before continuing to payment.',
}


def _checkout_protocol(data):
    """The PayPal checkout protocol a create_pending request declares.
    Returns (version, error_response): version is payments.CHECKOUT_VERSION for
    a client that sends paypal_checkout_version=2 and None for a legacy client
    (its order is stamped legacy and protected from cancellation). Once
    PAYPAL_REQUIRE_ATTEMPT_PROTOCOL is on, legacy clients get 409
    checkout_update_required instead of another payable order."""
    raw = data.get('paypal_checkout_version')
    if raw is None:
        if settings.PAYPAL_REQUIRE_ATTEMPT_PROTOCOL:
            return None, Response(CHECKOUT_UPDATE_REQUIRED, status=status.HTTP_409_CONFLICT)
        return None, None
    if isinstance(raw, bool) or raw != payments.CHECKOUT_VERSION:
        return None, Response(CHECKOUT_UPDATE_REQUIRED, status=status.HTTP_409_CONFLICT)
    return payments.CHECKOUT_VERSION, None


UNSUPPORTED_COUNTRY = {
    'error': 'Sorry, we currently ship to the United States and Canada only.',
    'code': 'unsupported_country',
}


def _checkout_country(address_country, posted_country=None):
    """The country that prices an order, taken from the SHIPPING ADDRESS (never
    from the separately posted `country` string). Returns (country, error)."""
    country = normalize_country(address_country)
    if country is None:
        return None, Response(UNSUPPORTED_COUNTRY, status=status.HTTP_400_BAD_REQUEST)
    if posted_country and normalize_country(posted_country) != country:
        logging.getLogger(__name__).warning(
            'Posted country %r differs from address country %r; using the address.',
            posted_country, address_country)
    return country, None


BLOCKED_ACCOUNT = {
    'error': 'This account is not able to sign in or place orders. Please contact support.',
    'code': 'account_blocked',
}
GENERIC_ORDER_ERROR = {'error': 'We could not create your order. Please try again.'}


def _blocked_response():
    return Response(BLOCKED_ACCOUNT, status=status.HTTP_403_FORBIDDEN)


def _email_is_blacklisted(email):
    """True when `email` belongs to an account staff have blacklisted (case
    insensitive). Used to stop NEW orders only; it must never be consulted
    when confirming a payment that PayPal already captured."""
    from Customer.models import CustomerInfo
    email = (email or '').strip()
    return bool(email) and CustomerInfo.objects.filter(
        username__iexact=email, in_blacklist=True).exists()


def _single_id(value):
    """A positive int id (also from a digit string) or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value < 2 ** 31 else None
    if isinstance(value, str) and value.isdigit() and len(value) < 10:
        return int(value)
    return None


def _int_id_list(value):
    """[1, 2] -> [1, 2]; anything else (not a list, bool/str/None inside,
    absurd length) -> None. Keeps ids safe to hand to the ORM."""
    if not isinstance(value, list) or len(value) > 200:
        return None
    if any(isinstance(v, bool) or not isinstance(v, int) for v in value):
        return None
    return value


def _placed_item_response(complete_set):
    """409 when the item belongs to a placed (paid / under-review) order."""
    order = complete_set.order
    if order is not None and payments.order_is_placed(order):
        return Response(
            {'error': 'This item is part of a placed order and can no longer be changed.',
             'code': 'item_on_placed_order'},
            status=status.HTTP_409_CONFLICT)
    return None


def _release_items_for_edit(complete_set, request=None):
    """
    Called before a cart item is changed or deleted (PATCH/DELETE).

    * Not on an order: nothing to do.
    * On a PLACED order (paid, under review, or any recorded payment): the item
      is part of what was bought and is frozen -> 409.
    * On a still-UNPAID pending checkout: the checkout is over the moment the
      customer edits what is in it, so it is cancelled first (exactly what the
      next create_pending would do anyway). This keeps cart edits working after
      an abandoned payment step; if a PayPal payment may be in flight -> 409.
    Returns None to proceed, or a 409 Response.
    """
    order = complete_set.order
    if order is None:
        return None
    placed = _placed_item_response(complete_set)
    if placed is not None:
        return placed
    # Scoped to the caller (their own orders and customer-less guest holds) and
    # re-checked under the order lock; a protected order -> 409.
    scope = None
    if request is not None:
        user = getattr(request, 'user', None)
        scope = ({user.pk, None} if user is not None and user.is_authenticated else {None})
    held = _cancel_orders(OrderInfo.objects.filter(pk=order.pk), allowed_customers=scope)
    if held:
        return _payment_in_progress_response(held, scope)
    complete_set.order = None
    return None


# Fields that identify a shipping address for "is this the same row?" checks.
# instruction / default_address are not part of that identity.
_ADDRESS_IDENTITY_FIELDS = (
    'full_name', 'phone', 'address', 'city', 'province_state', 'country', 'post_code',
)


def _clean_address_value(value):
    if value is None:
        return ''
    return str(value).strip()


def _posted_address_fields(data):
    """
    Address fields from create_pending, if the client sent them.
    Accepts address_data, a nested address object, or the same keys at the
    top level. Returns None when no address fields were posted.
    """
    raw = None
    for key in ('address_data', 'address'):
        candidate = data.get(key)
        if isinstance(candidate, dict):
            raw = candidate
            break
    if raw is None:
        if any(_clean_address_value(data.get(field)) for field in _ADDRESS_IDENTITY_FIELDS):
            raw = data
        else:
            return None
    return {field: _clean_address_value(raw.get(field)) for field in _ADDRESS_IDENTITY_FIELDS}


def _posted_address_id(data):
    """id from address_id, or from a nested address / address_data object."""
    address_id = data.get('address_id')
    if address_id not in (None, ''):
        return address_id
    for key in ('address', 'address_data'):
        nested = data.get(key)
        if isinstance(nested, dict) and nested.get('id') not in (None, ''):
            return nested.get('id')
    return None


def _identical_saved_address(customer, fields):
    from General.models import Address
    # Compare trimmed values in Python so a second post of the same form
    # matches a row that was saved with incidental whitespace.
    for row in Address.objects.filter(customer=customer).order_by('id'):
        if all(
            _clean_address_value(getattr(row, field)) == fields[field]
            for field in _ADDRESS_IDENTITY_FIELDS
        ):
            return row
    return None


def _resolve_checkout_address(user, data):
    """
    The address create_pending should attach. Never inserts a second copy
    of an address this customer already has.

    A posted id is reused as-is (the checkout used to clone that row into a
    new customer-owned Address, so going forward to payment and back to the
    address step listed the same address again). The same fields posted
    again, with no id, reuse the existing row instead of inserting another.
    """
    from General.models import Address

    address_id = _posted_address_id(data)
    if address_id not in (None, ''):
        try:
            address_id = int(address_id)
        except (TypeError, ValueError):
            return None, Response(
                {'error': 'Invalid address_id'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            # Locked: a concurrent edit/delete of the saved row waits for this
            # checkout's snapshot to be taken (and vice versa).
            return Address.objects.select_for_update().get(pk=address_id, customer=user), None
        except Address.DoesNotExist:
            return None, Response(
                {'error': 'Invalid address_id'}, status=status.HTTP_400_BAD_REQUEST)

    fields = _posted_address_fields(data)
    if fields is None or any(not fields[field] for field in _ADDRESS_IDENTITY_FIELDS):
        return None, Response(
            {'error': 'Invalid address_id'}, status=status.HTTP_400_BAD_REQUEST)

    existing = _identical_saved_address(user, fields)
    if existing is not None:
        return existing, None
    return Address.objects.create(customer=user, **fields), None


def _snapshot_order_address(address):
    """
    An immutable, UNOWNED copy of ``address`` for an order (customer=None, so
    it is not in the address book, cannot be edited or deleted through the
    saved-address API and never becomes a default address).

    create_pending snapshots the chosen saved address, so a later edit or
    delete of the address book entry cannot change where a pending or paid
    order ships (or its country / customs). An already-unowned address (guest
    checkout, an earlier snapshot) is returned unchanged.
    """
    from General.models import Address

    if address is None or address.customer_id is None:
        return address
    return Address.objects.create(
        customer=None,
        full_name=address.full_name,
        phone=address.phone,
        address=address.address,
        city=address.city,
        province_state=address.province_state,
        country=address.country,
        post_code=address.post_code,
        instruction=address.instruction,
        default_address=False,
    )


def _detach_paid_order_address(address):
    """Settlement-time freeze for LEGACY pending orders that still point at the
    saved row; a v2 order already carries its snapshot and passes through."""
    return _snapshot_order_address(address)


# ── Coupons ──────────────────────────────────────────────────────────────────

COUPON_INVALID_MESSAGE = 'This coupon code is not valid for this order.'


def _rule_error_response(exc):
    """400 for a CouponRuleError. Generic failures keep the exact legacy body."""
    body = {'error': exc.message, 'code': exc.code}
    body.update(exc.extra)
    return Response(body, status=status.HTTP_400_BAD_REQUEST)


def _resolve_coupon(code, customer, email=None):
    """
    Look up and validate a coupon code. `customer` is the CustomerInfo
    instance for an authenticated request, or None for a guest. `email` is the
    order email (None = not known yet, e.g. a cart preview without one).
    Returns (coupon, error_response) — exactly one of the two is non-None.

    Unknown / switched-off / meant-for-someone-else codes all get the same
    generic answer (audit P2-4); expiry, not-yet-valid, usage limits and the
    like get their own `code` (they only ever say something about a code the
    caller already holds). The minimum order amount needs the cart and is
    checked separately (_coupon_min_order_error).
    """
    from General import coupon_rules
    from General.models import Coupon
    if code is not None and not isinstance(code, str):
        code = ''
    code = (code or '').strip()
    if not code:
        return None, Response({'error': 'Coupon code is required.'}, status=status.HTTP_400_BAD_REQUEST)
    invalid = Response({'error': COUPON_INVALID_MESSAGE, 'code': 'invalid_coupon'},
                       status=status.HTTP_400_BAD_REQUEST)
    coupon = Coupon.objects.filter(code__iexact=code, online=True).order_by('id').first()
    if coupon is None:
        return None, invalid
    if coupon.valid_customer.exists():
        if not customer or not coupon.valid_customer.filter(id=customer.id).exists():
            return None, invalid
    norm_email = coupon_rules.normalize_email(email) if email is not None else None
    try:
        coupon_rules.check_coupon(coupon, customer, norm_email)
    except coupon_rules.CouponRuleError as exc:
        return None, _rule_error_response(exc)
    return coupon, None


def _coupon_min_order_error(coupon, complete_sets):
    """None, or a 400 Response when the cart is below the coupon's minimum."""
    from General import coupon_rules
    try:
        coupon_rules.check_min_order(coupon, complete_sets)
    except coupon_rules.CouponRuleError as exc:
        return _rule_error_response(exc)
    return None


def _preview_coupon_discount(coupon, customer, complete_sets):
    """
    Computes the discount `coupon` would apply against `complete_sets`,
    without creating or touching any real OrderInfo row — used for the
    real-time "Apply Coupon" check before checkout even starts. Reuses the
    exact same per-item OrderService methods that createPendingOrder /
    createPendingOrderGuest call for real at order-creation time (against an
    unsaved OrderInfo shell — those methods only ever read order.coupon_used
    / order.customer, never write), so this preview can't drift from the
    number actually applied later.
    """
    shell_order = OrderInfo(customer=customer, coupon_used=coupon)
    total_discount = Decimal('0')
    for cs in complete_sets:
        total_discount += Decimal(str(OrderService.calculate_frame_discount(shell_order, cs)))
        total_discount += Decimal(str(OrderService.calculate_lens_discount(shell_order, cs)))
    # Order-level discount comes off what is left after the item discounts,
    # exactly as calculate_sub_total applies it.
    items_total = OrderService.calculate_items_total(shell_order, complete_sets)
    order_discount = OrderService.calculate_order_discount(shell_order, items_total)
    total_discount += order_discount
    cap = coupon.max_discount_amount
    if cap is not None:
        # Same clamp calculate_sub_total applies (merchandise discount only).
        raw_total = sum((Decimal(str(cs.sub_total)) for cs in complete_sets), Decimal('0'))
        effective = raw_total - (items_total - order_discount)
        total_discount = min(effective, Decimal(str(cap)))
    return total_discount


def _total_coupon_saving(coupon, customer, complete_sets,
                         country=None, shipping_method=None, pair_count=None):
    """
    Returns (total_saving, item_saving).

    total_saving = per-item/lens/order coupon discount + the coupon's own
    shipping_discount_type/amount applied to the gross shipping cost the order
    would actually pay.  When country/shipping_method are absent (cart preview
    without full checkout context), ship_saving is 0.

    Note: BOGO may itself push sub_total below the free-shipping threshold,
    but that secondary threshold effect is NOT counted on the BOGO side —
    only the direct frame-price discount is used for the comparison.
    Consistently, we count only the coupon's explicit shipping_discount_type/
    amount here, not threshold effects on either side.
    """
    item_saving = _preview_coupon_discount(coupon, customer, complete_sets)

    if country and shipping_method and pair_count is not None:
        raw_total = sum(Decimal(str(cs.sub_total)) for cs in complete_sets)
        post_coupon_sub = max(Decimal('0'), raw_total - item_saving)
        gross_shipping = OrderService.calculate_shipping_cost(
            country, float(post_coupon_sub), shipping_method, pair_count,
        )
        shell = OrderInfo(customer=customer, coupon_used=coupon)
        ship_saving = OrderService.calculate_shipping_discount(shell, gross_shipping)
    else:
        ship_saving = Decimal('0')

    return item_saving + ship_saving, item_saving


class CouponQuote:
    """The discount decision for one cart: BOGO amount and free frames, the
    coupon's item saving and total saving, and which of the two applies."""
    __slots__ = ('bogo', 'bogo_ids', 'coupon_saving', 'total_coupon', 'applied')

    def __init__(self, bogo, bogo_ids, coupon_saving, total_coupon, applied):
        self.bogo = bogo
        self.bogo_ids = bogo_ids
        self.coupon_saving = coupon_saving   # items (frame + lens + order)
        self.total_coupon = total_coupon     # items + shipping
        self.applied = applied      # 'coupon' | 'bogo' | 'none'

    @property
    def shipping_saving(self):
        return self.total_coupon - self.coupon_saving


def _fresh_quote_sets(complete_set_ids):
    """The open (unsaved, unordered) pairs among ``complete_set_ids``, each
    priced from the price table as it is NOW, in memory only (nothing is
    written). Order creation freezes the same numbers with
    ``_reprice_linked_sets``; the cart GET shows them. Returns (sets, error):
    error is a 400 Response when a pair can no longer be made."""
    from Product.availability import frame_block_reason
    sets = list(CompleteSet.objects.filter(
        id__in=list(complete_set_ids), saved_for_later=False, order__isnull=True,
    ).select_related('frame__product').prefetch_related('frame__productPromotion'))
    # A pair whose frame cannot be sold (offline / sold out) is not part of
    # the basket: the cart shows it as unavailable and order creation refuses
    # it with 409, so it must not move the minimum, coupon, shipping or BOGO.
    sets = [cs for cs in sets if not frame_block_reason(cs.frame)]
    try:
        for complete_set in sets:
            complete_set.sub_total = OrderService.calculate_complete_set_sub_total(complete_set)
    except LensNotOffered as exc:
        return None, Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return sets, None


def _coupon_quote(coupon, customer, complete_sets, country, shipping_method):
    """THE quote logic, shared by validate_coupon (preview) and both
    create_pending views: coupon minimum, BOGO, coupon saving (items and
    shipping) and the bigger-saving-wins decision (a tie goes to the coupon).
    ``complete_sets`` must already carry their current prices
    (_fresh_quote_sets for a preview, the re-priced rows for an order).
    Returns (CouponQuote, None) or (None, 400 Response)."""
    if coupon:
        min_error = _coupon_min_order_error(coupon, complete_sets)
        if min_error:
            return None, min_error
    bogo = bogo_discount_for_sets(complete_sets)
    bogo_ids = bogo_free_item_ids(complete_sets)
    coupon_saving = Decimal('0')
    total_coupon = Decimal('0')
    applied = 'none'
    if coupon:
        total_coupon, coupon_saving = _total_coupon_saving(
            coupon, customer, complete_sets,
            country or None, shipping_method or None, len(complete_sets),
        )
        applied = 'bogo' if bogo > total_coupon else 'coupon'
    elif bogo > 0:
        applied = 'bogo'
    return CouponQuote(bogo, bogo_ids, coupon_saving, total_coupon, applied), None


# ── PayPal server-side verification ─────────────────────────────────────────
# Lives in Order/payments.py (shared with the webhook and the reconcile
# command). Re-exported here so existing imports keep working.
from . import payments  # noqa: E402
from .payments import (  # noqa: E402,F401
    PAYPAL_API_BASE, ORDER_CURRENCY, PAYPAL_ID_RE,
    _get_paypal_access_token, _fetch_paypal_order, _verify_and_extract_capture,
)


# ── CompleteSet CRUD ─────────────────────────────────────────────────────────

@api_view(['GET'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([IsAuthenticated])
def getCompleteSet(request):
    cart = getattr(request.user, 'shopping_cart', None)
    cart_set_ids = list(cart.eyeglasses_set.values_list('id', flat=True)) if cart else []
    order_set_ids = list(
        CompleteSet.objects.filter(order__customer=request.user).values_list('id', flat=True)
    )
    all_ids = set(cart_set_ids + order_set_ids)
    sets = CompleteSet.objects.filter(id__in=all_ids)
    serializer = CompleteSetSerializer(sets, many=True)
    return Response(serializer.data)


@api_view(['DELETE'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([AllowAny])
@guard_expected_account
def deleteCompleteSet(request, set_id):
    with transaction.atomic():
        # Locked and re-authorized (see updateCompleteSet).
        complete_set = lock_owned_complete_set(request, set_id)
        if complete_set is None:
            # Same answer for "doesn't exist" and "not yours" (no id probing).
            return Response({'error': 'Complete Set not found'}, status=status.HTTP_404_NOT_FOUND)
        # Opt-in guard for the add flow's "Go Back" cleanup, which may only
        # discard a pair nothing points at. (The cart's Remove button calls
        # this endpoint without the flag and must keep working on linked pairs.)
        from Customer.models import ShoppingCart as ShoppingCartModel
        if request.query_params.get('only_if_unlinked') == '1' and (
                complete_set.order_id is not None
                or ShoppingCartModel.objects.filter(eyeglasses_set=complete_set).exists()):
            return Response({
                'code': 'pair_in_use',
                'error': 'This pair is already in a cart or order, so it was kept.',
            }, status=status.HTTP_409_CONFLICT)
        blocked = _release_items_for_edit(complete_set, request)
        if blocked is not None:
            return blocked
        complete_set.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _create_payload_problem(data):
    """400 body when the parts of a create-pair payload that the serializer
    reads straight from the raw request are missing or malformed (they used
    to raise KeyError / TypeError / DoesNotExist -> HTTP 500), else None."""
    if not hasattr(data, 'get'):
        return {'error': 'A JSON object is required.'}
    frame = data.get('frame')
    if not isinstance(frame, dict) or not isinstance(frame.get('sku'), str) or not frame['sku'].strip():
        return {'frame': ['Expected an object with the frame { "sku": "<sku>" }.']}
    from Product.models import ProductInstance
    if not ProductInstance.objects.filter(sku=frame['sku']).exists():
        return {'frame': ['Frame not found.']}
    rx = data.get('prescription')
    if rx is not None and (not isinstance(rx, dict) or isinstance(rx.get('id'), bool)
                           or not isinstance(rx.get('id'), int)):
        return {'prescription': ['Expected an object with { "id": <number> }.']}
    return None


def _number_or_zero(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return number if number == number and abs(number) != float('inf') else 0.0


def build_price_check(request_data, instance):
    """
    Compare the frontend-submitted sub_total against the backend-calculated
    sub_total on the newly-created CompleteSet, and return a structured
    price_check dict for the API response.

    frontend_price_snapshot (optional in request body):
        { frame, usage, color, coating, index }  — the prices the frontend
        used when it calculated its sub_total.  Enables a per-item diff.
        Defaults to 0 for any missing key (shows full backend price as delta).
    """
    frontend_sub_total = _number_or_zero(request_data.get('sub_total'))
    backend_sub_total  = float(instance.sub_total)
    snapshot           = request_data.get('frontend_price_snapshot')
    if not isinstance(snapshot, dict):
        snapshot = {}

    breakdown = []

    # ── Frame ────────────────────────────────────────────────────────────────
    backend_frame  = float(instance.frame.price) if instance.frame else 0.0
    frontend_frame = _number_or_zero(snapshot.get('frame'))
    breakdown.append({
        'component':      'frame',
        'label':          f'Frame ({instance.frame.sku})',
        'frontend_price': frontend_frame,
        'backend_price':  backend_frame,
        'changed':        abs(backend_frame - frontend_frame) > 0.005,
    })

    # ── Lens options (skip null FKs — e.g. color_option is null when the
    #    selected function path doesn't require a color step) and coatings
    #    (many-to-many, one breakdown entry per attached coating). Coating
    #    frontend prices come from frontend_price_snapshot['coatings'],
    #    expected as {coating_id: price}; everything else defaults to 0
    #    when missing from the snapshot (shows full backend price as delta).
    coating_snapshot = snapshot.get('coatings')
    if not isinstance(coating_snapshot, dict):
        coating_snapshot = {}
    for item in get_complete_set_line_items(instance):
        component = item['component']
        backend_p = item['price']
        if component.startswith('coating_'):
            coating_id = component.split('_', 1)[1]
            frontend_p = _number_or_zero(coating_snapshot.get(coating_id))
        elif component.startswith('accessory_'):
            code = component.split('_', 1)[1]
            frontend_p = _number_or_zero(coating_snapshot.get(code, snapshot.get(component)))
        else:
            frontend_p = _number_or_zero(snapshot.get(component))
        breakdown.append({
            'component':      component,
            'label':          item['label'],
            'frontend_price': frontend_p,
            'backend_price':  backend_p,
            'changed':        abs(backend_p - frontend_p) > 0.005,
        })

    difference = round(backend_sub_total - frontend_sub_total, 2)
    return {
        'match':              abs(difference) < 0.005,
        'frontend_sub_total': frontend_sub_total,
        'backend_sub_total':  backend_sub_total,
        'difference':         difference,   # positive = price went up
        'breakdown':          breakdown,
    }


@api_view(['POST'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([AllowAny])
@throttle_classes([CompleteSetCreateThrottle])
def createCompleteSet(request):
    """Create one pair. Optional body fields (round 5):

    * ``idempotency_key`` (UUIDv4, #8): a retry of the same add returns the
      pair already made (200) instead of making another.
    * ``as_account`` (#9): the storefront believes the shopper is signed in;
      answer 403 ``not_authenticated`` BEFORE writing anything if the session
      is gone, so no guest pair is made behind the shopper's back.
    """
    from django.db import IntegrityError
    from rest_framework.serializers import ValidationError
    from Product.availability import frame_block_reason, frame_unavailable_body
    from Product.models import ProductInstance
    from .add_key import REUSED_BODY, as_account_requested, pair_fingerprint, parse_add_key
    from .ownership import owned_complete_sets, _is_authenticated

    problem = _create_payload_problem(request.data)
    if problem:
        return Response(problem, status=status.HTTP_400_BAD_REQUEST)
    try:
        key = parse_add_key(request.data.get('idempotency_key'))
    except ValidationError as exc:
        return Response(exc.detail, status=status.HTTP_400_BAD_REQUEST)
    if as_account_requested(request.data) and not _is_authenticated(request):
        return Response({
            'code': 'not_authenticated',
            'detail': 'Authentication credentials were not provided.',
            'error': 'Your session has expired. Please sign in again.',
        }, status=status.HTTP_403_FORBIDDEN)
    # P1-5: the page believes in another account than the one this session
    # now belongs to. Nothing is written and the key is not consumed.
    from Customer.account_guard import check_expected_account
    refused = check_expected_account(request)
    if refused is not None:
        return refused

    serializer = CompleteSetSerializer(
        data=request.data, context={'request': request})
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    fingerprint = pair_fingerprint(serializer.validated_data, request.data) if key else None

    def replay(existing):
        mine = (existing.order_id is None
                and existing.add_fingerprint == fingerprint
                and owned_complete_sets(request).filter(pk=existing.pk).exists())
        if not mine:
            return Response(REUSED_BODY, status=422)
        try:
            # The price check is recomputed from today's price table, not
            # the total stored at the first call.
            existing.sub_total = OrderService.calculate_complete_set_sub_total(existing)
            data = dict(CompleteSetSerializer(existing, context={'request': request}).data)
            data['price_check'] = build_price_check(request.data, existing)
        except LensNotOffered as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        data['replayed'] = True
        return Response(data, status=status.HTTP_200_OK)

    if key:
        existing = CompleteSet.objects.filter(add_key=key).first()
        if existing is not None:
            return replay(existing)

    # #5: a frame that is offline or sold out cannot start a new pair. A
    # replay above is never refused here; the link step decides.
    frame = ProductInstance.objects.get(sku=request.data['frame']['sku'])
    reason = frame_block_reason(frame)
    if reason:
        return Response(frame_unavailable_body(frame, reason), status=status.HTTP_409_CONFLICT)

    try:
        with transaction.atomic():
            instance = serializer.save(add_key=key, add_fingerprint=fingerprint)
            stamp_new_complete_set(request, instance)
    except IntegrityError:
        existing = CompleteSet.objects.filter(add_key=key).first() if key else None
        if existing is None:
            raise
        return replay(existing)
    response_data = dict(serializer.data)
    response_data['price_check'] = build_price_check(request.data, instance)
    response_data['replayed'] = False
    return Response(response_data, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([AllowAny])
def getTargetCompleteSet(request, set_id):
    complete_set = get_owned_complete_set(request, set_id)
    if complete_set is None:
        # Same answer for "doesn't exist" and "not yours" (no id probing).
        return Response({'error': 'Complete Set not found'}, status=status.HTTP_404_NOT_FOUND)
    serializer = CompleteSetSerializer(complete_set, many=False)
    return Response(serializer.data)


@api_view(['PATCH'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([AllowAny])
@guard_expected_account
def updateCompleteSet(request, set_id):
    # Locked and re-authorized in one transaction: a claim by an account (which
    # locks the same row) cannot be undone by an edit that read the pair before
    # it, and a session that lost the pair to a claim gets 404.
    with transaction.atomic():
        complete_set = lock_owned_complete_set(request, set_id)
        if complete_set is None:
            # Same answer for "doesn't exist" and "not yours" (no id probing).
            return Response({'error': 'Complete Set not found'}, status=status.HTTP_404_NOT_FOUND)
        return _update_locked_complete_set(request, complete_set)


def _update_locked_complete_set(request, complete_set):
    placed = _placed_item_response(complete_set)
    if placed is not None:
        return placed
    # #5: only a frame CHANGE is refused; editing the lenses of a pair whose
    # frame is unchanged must not fail here (the cart notice covers it).
    new_frame = request.data.get('frame') if hasattr(request.data, 'get') else None
    if isinstance(new_frame, dict) and new_frame.get('sku') and new_frame['sku'] != complete_set.frame.sku:
        from Product.availability import frame_block_reason, frame_unavailable_body
        from Product.models import ProductInstance
        target = ProductInstance.objects.filter(sku=new_frame['sku']).first()
        reason = frame_block_reason(target) if target else None
        if reason:
            return Response(frame_unavailable_body(target, reason), status=status.HTTP_409_CONFLICT)
    # #5: a saved-for-later pair whose frame cannot be sold does not go back
    # into the active cart (the UI disables "Move to cart"; this is the rule).
    wants_active = request.data.get('saved_for_later') in (False, 'false', 'False', 0, '0') \
        if hasattr(request.data, 'get') and 'saved_for_later' in request.data else False
    if wants_active and complete_set.saved_for_later:
        from Product.availability import frame_block_reason, frame_unavailable_body
        reason = frame_block_reason(complete_set.frame)
        if reason:
            return Response(frame_unavailable_body(complete_set.frame, reason), status=status.HTTP_409_CONFLICT)
    serializer = CompleteSetSerializer(
        instance=complete_set, data=request.data, partial=True, context={'request': request}
    )
    if serializer.is_valid():
        blocked = _release_items_for_edit(complete_set, request)
        if blocked is not None:
            return blocked
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)
    else:
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ── Order views ──────────────────────────────────────────────────────────────

@api_view(['GET'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([IsAuthenticated])
def getAllOrders(request):
    orders = OrderInfo.objects.filter(customer=request.user)
    serializer = OrderSerializer(orders, many=True)
    return Response(serializer.data)


@api_view(['GET'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([IsAuthenticated])
def getTargetOrder(request, id):
    try:
        order = OrderInfo.objects.get(id=id, customer=request.user)
    except OrderInfo.DoesNotExist:
        return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)
    serializer = OrderSerializer(order)
    return Response(serializer.data)


@api_view(['GET'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([AllowAny])
def getCompleteSetLoader(request, set_id):
    complete_set = get_owned_complete_set(request, set_id)
    if complete_set is None:
        # Same answer for "doesn't exist" and "not yours" (no id probing).
        return Response({'error': 'Complete Set not found'}, status=status.HTTP_404_NOT_FOUND)
    serializer = CompleteSetObjectSerializer(complete_set, many=False)
    return Response(serializer.data)


# ── Order helpers ─────────────────────────────────────────────────────────────

@api_view(['POST'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([AllowAny])
@throttle_classes([CouponBurstThrottle, CouponDayThrottle])
@guard_expected_account
def validateCoupon(request):
    """
    Real-time coupon-code check for the Checkout page's "Apply Coupon" box.
    No order needs to exist yet — works for both authenticated and guest
    checkout. Returns the discount this coupon would currently apply
    against the given cart items (see _preview_coupon_discount).

    Request body:
        code              — str
        complete_set_ids  — list[int]  (the customer's current free cart items)

    Response (200): { code, description, discount_amount }
    Response (400): { error, code } — one answer for every invalid code
    """
    code = request.data.get('code')
    complete_set_ids = _int_id_list(request.data.get('complete_set_ids') or [])
    if complete_set_ids is None:
        return Response({'error': 'complete_set_ids must be a list of ids.'},
                        status=status.HTTP_400_BAD_REQUEST)

    is_authenticated = bool(request.user and request.user.is_authenticated)
    customer = request.user if is_authenticated else None

    # Order email for the per-customer / personal-code rules: the account's
    # own email when signed in, else the optional `email` a guest typed.
    if is_authenticated:
        preview_email = getattr(request.user, 'email', None) or getattr(request.user, 'username', None)
    else:
        raw_email = request.data.get('email')
        preview_email = raw_email if isinstance(raw_email, str) and raw_email.strip() else None

    coupon, error = _resolve_coupon(code, customer, preview_email)
    if error:
        return error

    if not all(_caller_owns_complete_set(request, cs_id) for cs_id in complete_set_ids):
        return Response(
            {'error': 'One or more complete sets do not belong to you'},
            status=status.HTTP_403_FORBIDDEN,
        )

    # #C18 + checkout quote: ONE basket and ONE decision for every number
    # below (minimum order, coupon, shipping pair count, BOGO comparison).
    complete_sets, error = _fresh_quote_sets(complete_set_ids)
    if error:
        return error
    country = normalize_country(request.data.get('country')) or ''
    shipping_method = request.data.get('shipping_method') or ''
    quote, error = _coupon_quote(coupon, customer, complete_sets, country, shipping_method)
    if error:
        return error

    return Response({
        'code': coupon.code,
        'description': coupon.description or '',
        'discount_amount': str(quote.coupon_saving),
        # Same split the order uses: the order's coupon saving is
        # item_discount + shipping_discount when the coupon wins.
        'item_discount': str(quote.coupon_saving),
        'shipping_discount': str(quote.shipping_saving),
        'total_coupon_saving': str(quote.total_coupon),
        'bogo_discount': str(quote.bogo),
        'bogo_free_item_ids': quote.bogo_ids,
        'applied_discount': 'bogo' if quote.applied == 'bogo' else 'coupon',
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([IsAuthenticated])
@throttle_classes([GuardedCreatePendingThrottle])
@guard_expected_account
def createPendingOrder(request):
    """
    Create a pending (UNPAID) OrderInfo from the items in the customer's cart.

    Request body:
        complete_set_ids  – list[int]   IDs of CompleteSet rows to attach
        address_id        – int         FK to General.Address. Reused as-is;
                                        a second checkout with the same id does not
                                        insert another address row.
        address_data      – dict        optional, used only when address_id is
                                        omitted. Same fields posted again for this
                                        user reuse the existing row.
        shipping_method   – str         "Priority Shipping" or "UPS" (UPS: Canada only)
        country           – str         e.g. "United States"  (used for shipping calc)
        email             – str         customer e-mail for the order record
        coupon_code       – str         optional — validated for real here (see
                                         _resolve_coupon); an invalid/expired code
                                         fails the whole request rather than silently
                                         being dropped, so the total shown at Payment
                                         never surprises the customer either way.

    Response (201):
        { order_id, order_number, sub_total, shipping_cost, customs_fee,
          total_amount, coupon_code, discount_amount }
    """
    data             = request.data
    complete_set_ids = data.get('complete_set_ids', [])
    shipping_method  = data.get('shipping_method') or ''
    # Informational only: the country that prices the order is derived from
    # the shipping address below (_checkout_country), never from this string.
    posted_country   = data.get('country', '')
    email            = data.get('email', '') or ''
    coupon_code      = data.get('coupon_code')
    # Always prefer the authenticated user's e-mail over whatever the client sends.
    email = getattr(request.user, 'email', None) or getattr(request.user, 'username', None) or email

    # A blacklisted account may not start a NEW checkout. (confirm_payment
    # is deliberately not checked: a captured payment is always settled.)
    if request.user.in_blacklist:
        return _blocked_response()

    checkout_version, protocol_error = _checkout_protocol(data)
    if protocol_error is not None:
        return protocol_error

    if not complete_set_ids:
        return Response(
            {'error': 'complete_set_ids is required'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    complete_set_ids = _int_id_list(complete_set_ids)
    if complete_set_ids is None:
        return Response({'error': 'complete_set_ids must be a list of ids'},
                        status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(shipping_method, str) or not isinstance(coupon_code, (str, type(None))) \
            or not isinstance(email, str):
        return Response({'error': 'Invalid shipping_method, email or coupon_code'},
                        status=status.HTTP_400_BAD_REQUEST)

    # Every requested item must actually belong to this customer — otherwise
    # Step 0a below (which cancels whatever UNPAID order currently holds a
    # requested item) could be pointed at a stranger's in-progress checkout.
    if not all(_caller_owns_complete_set(request, cs_id) for cs_id in complete_set_ids):
        return Response(
            {'error': 'One or more complete sets do not belong to you'},
            status=status.HTTP_403_FORBIDDEN,
        )

    coupon = None
    if coupon_code:
        coupon, error = _resolve_coupon(coupon_code, request.user, email)
        if error:
            return error

    with transaction.atomic():
        # ── Step 0a: item-based cleanup (runs BEFORE validation) ─────────────
        # Cancel any UNPAID orders that currently own the requested items,
        # regardless of who created them.  This recovers items stuck because of:
        #   • Orders created before customer= FK was added  (customer=NULL)
        #   • Frontend cancel failures  (network error, page refresh, tab close)
        # ALL CompleteSet rows on those orders are freed — not just the requested
        # ones — so the order is left in a consistent state.
        # Both passes (items, then this customer's stale orders) are collected
        # FIRST and handed to ONE _cancel_orders call: the PayPal lookups all
        # happen before any row lock is taken, and order rows, then pair rows,
        # are locked in primary-key order. This keeps lock acquisition
        # consistently ordered; it is not a proof against every possible
        # deadlock (PostgreSQL would abort one request, which then fails).
        #
        # ── Step 0b (included below): age-based expiry ─────────────────────────
        # Cancel this customer's OTHER unpaid orders, but only ones that have
        # actually gone stale (no payment for PENDING_ORDER_EXPIRY) — not every
        # unrelated pending order just because they're checking out again.
        # Wiping out everything unconditionally on every checkout attempt is
        # what produced ghost 404s.
        expiry_cutoff = timezone.now() - PENDING_ORDER_EXPIRY
        cleanup_ids = set(
            OrderInfo.objects.filter(
                completeset__id__in=complete_set_ids,
                payment_status='UNPAID',
            ).exclude(order_status='CANCELED').values_list('pk', flat=True)
        ) | set(
            OrderInfo.objects.filter(
                customer=request.user,
                payment_status='UNPAID',
                created_at__lt=expiry_cutoff,
            ).exclude(order_status='CANCELED').values_list('pk', flat=True)
        )
        # Only this customer's own orders, or guest orders (customer NULL: a
        # guest hold carried over by sign-in / cart merge), may be released.
        held = _cancel_orders(OrderInfo.objects.filter(pk__in=cleanup_ids),
                              allowed_customers={request.user.pk, None})

        # ── Validate (after cleanup so freed items now pass) ────────────────────
        # select_for_update() locks these specific rows for the rest of this
        # transaction: a second, overlapping createPendingOrder call for any
        # of the same items has to wait here until we commit, then re-reads
        # their now-current state — closing the race where two concurrent
        # requests could otherwise both pass this check before either one
        # actually claimed the items, leaving one of them with an OrderInfo
        # row that has a total but no real items attached.
        locked_sets = list(
            CompleteSet.objects.select_for_update().filter(id__in=complete_set_ids).order_by("pk")
        )
        valid_sets = [
            cs for cs in locked_sets if cs.order_id is None and not cs.saved_for_later
        ]
        # Ownership judged again with the rows locked: a claim by another
        # account that landed after the first check revokes this request.
        if owned_complete_sets(request).filter(id__in=complete_set_ids).count() \
                != len(set(complete_set_ids)):
            transaction.set_rollback(True)
            return Response(
                {'error': 'One or more complete sets do not belong to you'},
                status=status.HTTP_403_FORBIDDEN,
            )
        if len(valid_sets) != len(complete_set_ids):
            # Refusing: undo the cleanup above too (a cancellation must not
            # commit when the request as a whole is turned down).
            transaction.set_rollback(True)
            if held and any(cs.order_id in held for cs in locked_sets):
                # An earlier checkout for THESE items has a PayPal payment that
                # may be real; it was deliberately not cancelled. (A held order
                # unrelated to the requested items is not the reason for the
                # refusal: that stays a 400.)
                return _payment_in_progress_response(held, {request.user.pk, None})
            return Response(
                {'error': 'One or more complete sets are invalid or already attached to an order'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        frame_problem = _frame_unavailable_response(valid_sets)
        if frame_problem is not None:
            return frame_problem

        # ── Address ──────────────────────────────────────────────────────────
        # The selected saved address is reused (the address book never gets a
        # duplicate when the customer steps back and forth), but the ORDER is
        # given an immutable unowned snapshot of it below.
        saved_address, address_error = _resolve_checkout_address(request.user, data)
        if address_error:
            transaction.set_rollback(True)
            return address_error
        # The order gets its OWN unowned copy (same transaction: a refused
        # checkout rolls it back). Shipping country, pricing and OrderInfo.address
        # all use the snapshot, never the editable address-book row.
        order_address = _snapshot_order_address(saved_address)

        # Country (customs fee, UPS) comes from the address we will ship to,
        # and only the United States and Canada are served. Roll the whole
        # transaction back on refusal (step 0 cancellations, a new address).
        country, country_error = _checkout_country(order_address.country, posted_country)
        if country_error:
            transaction.set_rollback(True)
            return country_error

        # ── Step 1: create the OrderInfo shell ─────────────────────────────────
        try:
            order = OrderInfo(
                customer=request.user,
                email=email,
                order_number=generate_order_number(),
                order_status='PROCESSING',
                payment_status='UNPAID',
                payment_type='paypal',
                paypal_checkout_version=checkout_version,
                address=order_address,
                shipping_company=OrderService.normalize_shipping_method(
                    country, shipping_method),
                coupon_used=coupon,
                comment='',
                refound_status='',
                refound_amount=0,
                sub_total=0,
                shipping_cost=0,
                total_amount=0,
            )
            save_new_order(order)
        except Exception:
            logging.getLogger(__name__).exception('Could not create the pending order')
            transaction.set_rollback(True)
            return Response(GENERIC_ORDER_ERROR, status=status.HTTP_400_BAD_REQUEST)

        # ── Step 2: link the complete sets ─────────────────────────────────────
        CompleteSet.objects.filter(id__in=complete_set_ids).update(order=order)

        # The price sheet (when loaded) is authoritative. Recompute before
        # the order total is taken from the stored sub_totals, so a cart
        # saved under the old add-on stack cannot be charged at that price.
        refused = _reprice_linked_sets(complete_set_ids)
        if refused is not None:
            return refused

        # ── BOGO vs coupon ─────────────────────────────────────────────────────
        # Decide which discount applies (bigger saving wins; tie goes to coupon).
        # Must run before calculate_sub_total, which reads order.coupon_used.
        linked_sets_list = list(
            CompleteSet.objects
            .select_related('frame__product')
            .prefetch_related('frame__productPromotion')
            .filter(order=order)
        )
        quote, quote_error = _coupon_quote(
            coupon, request.user, linked_sets_list, country, shipping_method)
        if quote_error:
            # Undo the whole attempt (cancellations, address, order shell).
            transaction.set_rollback(True)
            return quote_error
        bogo, bogo_ids = quote.bogo, quote.bogo_ids
        coupon_saving = quote.coupon_saving
        applied_discount = quote.applied
        if coupon and applied_discount == 'bogo':
            order.coupon_used = None
            OrderInfo.objects.filter(pk=order.pk).update(coupon_used=None)

        # ── Step 3: calculate totals ───────────────────────────────────────────
        # order.coupon_used is correct now (None if BOGO won above), so
        # calculate_sub_total takes the right path and calculate_shipping_discount
        # returns 0 when no coupon is active.
        totals = OrderService.compute_checkout_totals(order, country, shipping_method)
        shipping_discount   = totals['shipping_discount']
        order.sub_total     = totals['sub_total']
        order.shipping_cost = totals['shipping_cost']
        order.customs_fee   = totals['customs_fee']
        order.total_amount  = totals['total_amount']

        OrderInfo.objects.filter(pk=order.pk).update(
            sub_total=order.sub_total,
            shipping_cost=order.shipping_cost,
            customs_fee=order.customs_fee,
            total_amount=order.total_amount,
        )

        # "You saved $X" — stored for admin/email; totals already include it.
        if applied_discount == 'coupon':
            discount_amount = money(coupon_saving + Decimal(str(shipping_discount)))
        elif applied_discount == 'bogo':
            discount_amount = bogo
        else:
            discount_amount = Decimal('0')
        if discount_amount > 0:
            OrderInfo.objects.filter(pk=order.pk).update(discount=discount_amount)

    return Response(
        {
            'order_id':           order.pk,
            'order_number':       order.order_number,
            'sub_total':          str(money(order.sub_total)),
            'shipping_cost':      str(money(order.shipping_cost)),
            'customs_fee':        str(money(order.customs_fee)),
            'total_amount':       str(money(order.total_amount)),
            'coupon_code':        order.coupon_used.code if order.coupon_used else None,
            'discount_amount':    str(discount_amount),
            'bogo_discount':      str(bogo),
            'bogo_free_item_ids': bogo_ids,
            'applied_discount':   applied_discount,
            'complete_set_ids':   sorted(cs.pk for cs in linked_sets_list),
            'paypal_checkout_version': checkout_version,
        },
        status=status.HTTP_201_CREATED,
    )


@api_view(['POST'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([IsAuthenticated])
@guard_expected_account
def confirmPayment(request):
    """
    Record a completed PayPal payment and mark the order as PAID.

    Request body:
        order_id         – int    our internal OrderInfo PK
        paypal_order_id  – str    PayPal order ID (from actions.order.capture()'s
                                   `details.id`) — looked up directly against
                                   PayPal's own servers below, never trusted
                                   as-is.

    Response (200):
        { success: true, order_number }
    """
    data              = request.data
    order_id          = data.get('order_id')
    paypal_order_id   = data.get('paypal_order_id', '')

    if not order_id:
        return Response({'error': 'order_id is required'}, status=status.HTTP_400_BAD_REQUEST)
    if not paypal_order_id:
        return Response({'error': 'paypal_order_id is required'}, status=status.HTTP_400_BAD_REQUEST)
    try:
        order_id = int(order_id)
    except (TypeError, ValueError):
        return Response({'error': 'Invalid order_id'}, status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(paypal_order_id, str):
        return Response({'error': 'Invalid paypal_order_id'}, status=status.HTTP_400_BAD_REQUEST)

    result = payments.settle_order_payment(
        {'pk': order_id, 'customer': request.user}, paypal_order_id,
        payment_response=data.get('payment_response'))
    if result.outcome == 'paid':
        _log_blocked_frames_after_payment(result.order)
        # Remove paid items from all shopping carts and send the confirmation
        # e-mail (a mail failure never breaks the response).
        payments.finalize_paid_order(result.order)
    return Response(result.body, status=result.http_status)


@api_view(['DELETE'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([IsAuthenticated])
@guard_expected_account
def cancelPendingOrder(request, order_id):
    """
    Cancel a pending (UNPAID) order created by createPendingOrder.

    Unlinks the attached CompleteSet objects (so they return to the cart) and
    marks the OrderInfo as CANCELED rather than deleting it — it stays visible
    in the customer's order history. Used when the user goes back from the
    Payment step.
    """
    # The account's own order, or a guest order whose pair the sign-in merge
    # recovered for this account (the pair is stamped created_by=this user by
    # the exclusive claim; the order itself stays customer-less). Without the
    # second case such a hold could be released by nobody once the session
    # lost its pending-order id.
    order = OrderInfo.objects.filter(
        Q(customer=request.user)
        | Q(customer__isnull=True, completeset__created_by=request.user),
        pk=order_id, payment_status='UNPAID').distinct().first()
    if order is None:
        return Response({'error': 'Pending order not found'}, status=status.HTTP_404_NOT_FOUND)

    # Never cancel an order whose PayPal payment may be real (P0-1).
    held = _cancel_orders(OrderInfo.objects.filter(pk=order.pk),
                          allowed_customers={request.user.pk, None})
    if held:
        return _payment_in_progress_response(held, {request.user.pk, None})

    return Response(status=status.HTTP_204_NO_CONTENT)


# ── PayPal payment attempts (begin / attach / status) ─────────────────────────
#
# Protocol (frontend contract):
#   1. create_pending(_guest) with paypal_checkout_version=2 -> frozen order
#   2. POST begin_paypal_attempt {order_id, attempt_id}  -> marker committed;
#      only now may the browser call PayPal's create-order
#   3. POST attach_paypal_order {order_id, attempt_id, paypal_order_id} -> the
#      server fetched the PayPal order and verified amount/USD/merchant/binding;
#      only on {ok, verified: true} may createOrder resolve the id to the SDK
# Every non-2xx answer means "do not continue". An order with a marker is never
# cancelled (see _cancel_orders / payments.cancellation_block_reason).

def _attempt_error(http_status, code, message, **extra):
    body = {'error': message, 'code': code}
    body.update(extra)
    return Response(body, status=http_status)


def _problem_response(problem):
    """Response for a payments.* (status, code, message[, extra]) problem tuple."""
    http_status, code, message, *rest = problem
    return _attempt_error(http_status, code, message, **(rest[0] if rest else {}))


def _parse_attempt_id(raw):
    """UUID from a string, else None."""
    if not isinstance(raw, str) or len(raw) > 64:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def _attempt_amount_body(order, attempt_id, state):
    body = {
        'attempt_id': str(attempt_id),
        'order_id': order.pk,
        'order_number': order.order_number,
        'amount': str(payments.expected_amount(order.total_amount)),
        'currency': payments.ORDER_CURRENCY,
        'state': state,
    }
    if state == 'attached':
        body['paypal_order_id'] = order.paypal_order_id
    return body


def _begin_paypal_attempt(order_filter, data):
    """Register (idempotently) that this order is about to open PayPal. The
    marker is committed before this returns, so a cancellation that wins the
    row lock later sees it and refuses, and one that won it first makes this
    answer order_not_payable."""
    attempt_id = _parse_attempt_id(data.get('attempt_id'))
    if attempt_id is None:
        return _attempt_error(400, 'invalid_attempt_id', 'attempt_id must be a UUID')
    # Resuming an attached attempt: ask PayPal (outside the row lock) what state
    # the attached order is in BEFORE handing its id back. An approved/completed
    # one must go to recovery (status / settlement), not back into the popup.
    resume_check = None
    peek = OrderInfo.objects.filter(**order_filter).first()
    if (peek is not None and peek.paypal_attempt_id == attempt_id and peek.paypal_order_id
            and not payments.has_payment_evidence(peek)):
        remote = payments._fetch_paypal_order(peek.paypal_order_id)
        if remote is None:
            return _attempt_error(
                503, 'paypal_verification_unavailable',
                'We could not verify your PayPal checkout right now. Please try again.')
        resume_check = (peek.paypal_order_id, remote)
        refusal = payments.inspect_paypal_for_attachment(
            remote, peek.total_amount, peek.order_number, peek.paypal_order_id,
            strict=peek.paypal_checkout_version == payments.CHECKOUT_VERSION)
        if refusal:
            if refusal[1] != 'payment_in_progress':
                refusal = (409, 'paypal_order_unusable',
                           'The PayPal order for this checkout can no longer be used. '
                           'Please contact support; do not pay again.')
            body = dict(PAYMENT_IN_PROGRESS) if refusal[1] == 'payment_in_progress' else {}
            body.update({'code': refusal[1], 'order_number': peek.order_number,
                         'payment_state': 'unresolved', 'can_retry_payment': False})
            if refusal[1] != 'payment_in_progress':
                body['error'] = refusal[2]
            return Response(body, status=status.HTTP_409_CONFLICT)
    with transaction.atomic():
        try:
            order = OrderInfo.objects.select_for_update().get(**order_filter)
        except OrderInfo.DoesNotExist:
            return _attempt_error(404, 'order_not_found', 'Order not found')
        # Cheap locked state validation FIRST: a settled / under-review order answers
        # 409 order_not_payable (payment_state paid/received), never a misleading 503.
        problem = payments.payable_state_problem(order, check_quote=False)
        if problem:
            return _problem_response(problem)
        if (order.paypal_order_id and order.paypal_attempt_id == attempt_id
                and (resume_check is None or resume_check[0] != order.paypal_order_id)):
            # attached between the peek and the lock: make the caller retry
            return _attempt_error(503, 'paypal_verification_unavailable',
                                  'Please try again.')
        if order.paypal_attempt_id and order.paypal_attempt_id != attempt_id:
            body = dict(PAYMENT_IN_PROGRESS)
            body.update({'order_number': order.order_number,
                         'payment_state': 'unresolved', 'can_retry_payment': False})
            return Response(body, status=status.HTTP_409_CONFLICT)
        problem = payments.payable_state_problem(order)   # items, quote, coupon, again
        if problem:
            return _problem_response(problem)
        if order.paypal_attempt_id and order.paypal_order_id:
            # Same attempt, PayPal order already attached: recovery, never a
            # second PayPal order. Only handed back after the fresh local
            # checks above and the provider-state check done by the caller.
            return Response(_attempt_amount_body(order, attempt_id, 'attached'))
        if not order.paypal_attempt_id:
            OrderInfo.objects.filter(pk=order.pk).update(
                paypal_attempt_id=attempt_id, paypal_attempt_started_at=timezone.now())
            order.refresh_from_db()
        return Response(_attempt_amount_body(order, attempt_id, 'started'))


def _attach_gate(order, paypal_order_id, attempt_id):
    """Cheap local checks for attach. Returns a Response (refuse), the string
    'attached' (this exact id is already attached: idempotent, but it is still
    re-verified with PayPal and re-priced before it is handed back), or None."""
    problem = payments.payable_state_problem(order, check_quote=False)
    if problem:
        return _problem_response(problem)
    if order.paypal_attempt_id:
        if attempt_id is None or order.paypal_attempt_id != attempt_id:
            return _attempt_error(
                409, 'paypal_attempt_mismatch',
                'This payment attempt does not match the one registered for the order.')
    elif order.paypal_checkout_version == payments.CHECKOUT_VERSION:
        # A v2 checkout must register its attempt (begin_paypal_attempt) before
        # any PayPal order can be attached; only explicitly legacy orders may
        # attach without one.
        return _attempt_error(
            409, 'paypal_attempt_mismatch',
            'No payment attempt was registered for this order.')
    elif attempt_id is not None:
        return _attempt_error(
            409, 'paypal_attempt_mismatch', 'No payment attempt was registered for this order.')
    if order.paypal_order_id:
        if order.paypal_order_id == paypal_order_id:
            return 'attached'
        return _attempt_error(
            409, 'paypal_attempt_mismatch',
            'A different PayPal order is already attached to this checkout.')
    return None


def _attach_paypal_order(order_filter, data):
    """Verify, then remember, the PayPal order the browser created for this
    order's attempt. PayPal is asked by the server (outside the row lock); the
    amount (exactly the frozen total, USD), merchant and order-number binding
    are checked; then the order is locked and every local fact is re-checked
    before the id is stored. Anything else is a 4xx/5xx that must stop the
    checkout: there is no "ignore and continue"."""
    paypal_order_id = data.get('paypal_order_id')
    if not isinstance(paypal_order_id, str) or not payments.PAYPAL_ID_RE.match(paypal_order_id):
        return _attempt_error(400, 'invalid_paypal_order', 'Invalid paypal_order_id')
    raw_attempt = data.get('attempt_id')
    attempt_id = None
    if raw_attempt is not None:
        attempt_id = _parse_attempt_id(raw_attempt)
        if attempt_id is None:
            return _attempt_error(400, 'invalid_attempt_id', 'attempt_id must be a UUID')

    def verified(order):
        body = {'ok': True, 'verified': True, 'paypal_order_id': paypal_order_id,
                'order_number': order.order_number}
        if order.paypal_attempt_id:
            body['attempt_id'] = str(order.paypal_attempt_id)
        return Response(body, status=status.HTTP_200_OK)

    order = OrderInfo.objects.filter(**order_filter).first()
    if order is None:
        return _attempt_error(404, 'order_not_found', 'Order not found')
    gate = _attach_gate(order, paypal_order_id, attempt_id)
    if gate is not None and gate != 'attached':
        return gate

    paypal_order = payments._fetch_paypal_order(paypal_order_id)
    if paypal_order is None:
        return _attempt_error(
            503, 'paypal_verification_unavailable',
            'We could not verify your PayPal checkout right now. Please try again.')
    refusal = payments.inspect_paypal_for_attachment(
        paypal_order, order.total_amount, order.order_number, paypal_order_id,
        strict=order.paypal_checkout_version == payments.CHECKOUT_VERSION)
    if refusal:
        logging.getLogger(__name__).warning(
            'Refused PayPal order %s for order %s: %s', paypal_order_id,
            order.order_number, refusal[2])
        return _attempt_error(*refusal)

    with transaction.atomic():
        try:
            locked = OrderInfo.objects.select_for_update().get(**order_filter)
        except OrderInfo.DoesNotExist:
            return _attempt_error(404, 'order_not_found', 'Order not found')
        gate = _attach_gate(locked, paypal_order_id, attempt_id)
        if gate is not None and gate != 'attached':
            return gate
        if locked.total_amount != order.total_amount:
            return _attempt_error(
                409, 'checkout_changed',
                'Your checkout changed. Please review it and try again.')
        problem = payments.payable_state_problem(locked)   # items, frames, pricing, coupon
        if problem:
            return _problem_response(problem)
        if gate == 'attached':
            return verified(locked)
        OrderInfo.objects.filter(pk=locked.pk).update(paypal_order_id=paypal_order_id)
        locked.paypal_order_id = paypal_order_id
    return verified(locked)


def _order_id_from(data):
    return _single_id(data.get('order_id'))


@api_view(['POST'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([IsAuthenticated])
@throttle_classes([GuardedPaypalAttemptThrottle])
@guard_expected_account
def beginPaypalAttempt(request):
    """POST {order_id, attempt_id}: register a payment attempt for the caller's
    order BEFORE PayPal is opened. 200 {attempt_id, order_id, order_number,
    amount, currency: "USD", state: "started" | "attached"[, paypal_order_id]}."""
    order_id = _order_id_from(request.data)
    if order_id is None:
        return _attempt_error(400, 'invalid_order_id', 'order_id is required')
    return _begin_paypal_attempt({'pk': order_id, 'customer': request.user}, request.data)


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
@throttle_classes([PaypalAttemptThrottle])
def beginPaypalAttemptGuest(request):
    """Guest version of beginPaypalAttempt (session-owned order)."""
    order_id = _order_id_from(request.data)
    if order_id is None or request.session.get('guest_pending_order_id') != order_id:
        return _attempt_error(404, 'order_not_found', 'Order not found')
    return _begin_paypal_attempt({'pk': order_id, 'customer': None}, request.data)


@api_view(['POST'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([IsAuthenticated])
@throttle_classes([GuardedPaypalAttemptThrottle])
@guard_expected_account
def attachPaypalOrder(request):
    """POST {order_id, attempt_id, paypal_order_id}: verify (server-side, with
    PayPal) and attach the PayPal order. 200 {ok: true, verified: true,
    paypal_order_id, order_number, attempt_id}; anything else must stop the
    checkout. ``attempt_id`` may be omitted only by legacy clients, and then
    only for an order with no registered attempt."""
    order_id = _order_id_from(request.data)
    if order_id is None:
        return _attempt_error(400, 'invalid_order_id', 'order_id is required')
    return _attach_paypal_order({'pk': order_id, 'customer': request.user}, request.data)


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
@throttle_classes([PaypalAttemptThrottle])
def attachPaypalOrderGuest(request):
    """Guest version of attachPaypalOrder (session-owned order)."""
    order_id = _order_id_from(request.data)
    if order_id is None or request.session.get('guest_pending_order_id') != order_id:
        return _attempt_error(404, 'order_not_found', 'Order not found')
    return _attach_paypal_order({'pk': order_id, 'customer': None}, request.data)


def _attempt_status_response(order):
    state = payments.attempt_state(order)
    return Response({
        'order_id': order.pk,
        'order_number': order.order_number,
        # none | started | attached | received | paid | cancelled | unresolved
        'state': state,
        'attempt_id': str(order.paypal_attempt_id) if order.paypal_attempt_id else None,
        'paypal_order_id': order.paypal_order_id or None,
        'payment_status': order.payment_status,
        'needs_review': order.needs_review,
        'can_retry_payment': state == 'none',
    })


@api_view(['GET'])
@authentication_classes(AUTH_CLASSES)
@permission_classes([IsAuthenticated])
@throttle_classes([GuardedPaypalAttemptThrottle])
@guard_expected_account
def paypalAttemptStatus(request):
    """GET ?order_id=: stored attempt state of the caller's own order (read
    only; never contacts PayPal, never settles or releases anything)."""
    order_id = _order_id_from(request.query_params)
    # The account's own order, or an UNPAID guest order whose pair the sign-in
    # merge recovered for this account (same ownership rule as cancelPendingOrder,
    # so a hold that refuses release can also be inspected).
    order = (OrderInfo.objects.filter(
        Q(customer=request.user)
        | Q(customer__isnull=True, payment_status='UNPAID',
            completeset__created_by=request.user),
        pk=order_id).distinct().first() if order_id else None)
    if order is None:
        return _attempt_error(404, 'order_not_found', 'Order not found')
    return _attempt_status_response(order)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
@throttle_classes([PaypalAttemptThrottle])
def paypalAttemptStatusGuest(request):
    """Guest version of paypalAttemptStatus: the session's pending order or one
    of its recent orders."""
    order_id = _order_id_from(request.query_params)
    owned = ([request.session.get('guest_pending_order_id')]
             + list(request.session.get('guest_recent_orders') or []))
    order = (OrderInfo.objects.filter(pk=order_id, customer=None).first()
             if order_id and order_id in owned else None)
    if order is None:
        return _attempt_error(404, 'order_not_found', 'Order not found')
    return _attempt_status_response(order)


# ── Guest checkout helpers ────────────────────────────────────────────────────

def _get_or_create_guest_cart(request):
    """Return a ShoppingCart tied to the current Django session."""
    from Customer.models import ShoppingCart as ShoppingCartModel
    cart_id = request.session.get('guest_cart_id')
    if cart_id:
        try:
            return ShoppingCartModel.objects.get(pk=cart_id)
        except ShoppingCartModel.DoesNotExist:
            pass
    cart = ShoppingCartModel.objects.create()
    request.session['guest_cart_id'] = cart.pk
    request._guest_cart_created_here = True
    return cart


def _session_still_holds_guest_cart(request, cart_id):
    """True while the STORED session still names ``cart_id`` as its guest cart.
    The request's own session was read before it waited for the cart lock; a
    sign-in merge that released the cart meanwhile saved the session in the
    same transaction, so the stored copy is the truth once the lock is held."""
    if getattr(request, '_guest_cart_created_here', False):
        return True
    key = request.session.session_key
    if not key:
        return True
    from importlib import import_module
    from django.conf import settings
    stored = import_module(settings.SESSION_ENGINE).SessionStore(session_key=key)
    return stored.get('guest_cart_id') == cart_id


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
def guestCart(request):
    """
    Manage a session-based shopping cart for unauthenticated users.

    POST body:
        action           – "get" | "add" | "remove"
        complete_set_id  – int (required for add/remove)
    """
    from Customer.serializer import ShoppingCartSerializer
    action = request.data.get('action', 'get')
    cart = _get_or_create_guest_cart(request)

    if action == 'add':
        cs_id = _single_id(request.data.get('complete_set_id'))
        # Only an item this session created (or already holds) and that is not
        # on an order. Anything else is silently ignored, exactly like a
        # missing id, so another shopper's item can't be pulled in by id.
        # (A tab that has not noticed it is signed in may put the account's own
        # pair here; merge_with only lets a pair into an account cart if that
        # account may hold it, so it can never reach another account.)
        if cs_id and CompleteSet.objects.filter(id=cs_id, order__isnull=True).exists() \
                and _caller_owns_complete_set(request, cs_id):
            from Customer.models import ShoppingCart as ShoppingCartModel
            with transaction.atomic():
                # Serialize with a sign-in merge of this cart (it locks the same row).
                locked_cart = ShoppingCartModel.objects.select_for_update().filter(pk=cart.pk).first()
                if locked_cart is None or not _session_still_holds_guest_cart(request, cart.pk):
                    # A sign-in merge closed this cart (deleted it, or kept it
                    # for a pair that was refused) after the request resolved
                    # it: nothing may be added to it. The pair exists; adding
                    # it again as the signed-in shopper works.
                    return Response(
                        {'error': 'Your cart changed because you signed in. Please press Add to Cart again.',
                         'code': 'guest_cart_closed'},
                        status=status.HTTP_409_CONFLICT)
                # The pair is locked and ownership judged again: an account
                # that claimed it meanwhile revokes this session's access.
                if lock_owned_complete_set(request, cs_id) is None \
                        or CompleteSet.objects.filter(id=cs_id, order__isnull=False).exists():
                    return Response(ShoppingCartSerializer(locked_cart, context={'guest_view': request}).data)
                if not cart.eyeglasses_set.filter(id=cs_id).exists():
                    # #5: a frame that cannot be sold cannot be newly added.
                    from Product.availability import blocked_items, blocked_items_body
                    blocked = blocked_items(CompleteSet.objects.filter(id=cs_id).select_related('frame'))
                    if blocked:
                        return Response(blocked_items_body(blocked), status=status.HTTP_409_CONFLICT)
                cart.eyeglasses_set.add(cs_id)
    elif action == 'remove':
        cs_id = _single_id(request.data.get('complete_set_id'))
        if cs_id:
            cart.eyeglasses_set.remove(cs_id)

    serializer = ShoppingCartSerializer(cart, context={'guest_view': request})
    return Response(serializer.data)


# ── Guest order creation ──────────────────────────────────────────────────────

@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
@throttle_classes([CreatePendingThrottle])
def createPendingOrderGuest(request):
    """
    Create a pending (UNPAID) OrderInfo for a guest (unauthenticated) user.

    Request body:
        complete_set_ids  – list[int]
        email             – str  (required)
        address_data      – dict {full_name, phone, address, city, province_state, country, post_code}
        shipping_method   – str
        country           – str
    """
    from General.models import Address

    data             = request.data
    complete_set_ids = data.get('complete_set_ids', [])
    raw_email        = data.get('email') or ''
    address_data     = data.get('address_data', {})
    shipping_method  = data.get('shipping_method') or ''
    posted_country   = data.get('country', '')
    coupon_code      = data.get('coupon_code')

    if not isinstance(raw_email, str):
        return Response({'error': 'A valid email is required for guest checkout'},
                        status=status.HTTP_400_BAD_REQUEST)
    email = raw_email.strip()
    if not email:
        return Response({'error': 'Email is required for guest checkout'},
                        status=status.HTTP_400_BAD_REQUEST)
    if not complete_set_ids:
        return Response({'error': 'complete_set_ids is required'},
                        status=status.HTTP_400_BAD_REQUEST)
    complete_set_ids = _int_id_list(complete_set_ids)
    if complete_set_ids is None:
        return Response({'error': 'complete_set_ids must be a list of ids'},
                        status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(shipping_method, str) or not isinstance(coupon_code, (str, type(None))):
        return Response({'error': 'Invalid shipping_method or coupon_code'},
                        status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(address_data, dict):
        return Response({'error': 'address_data is required'},
                        status=status.HTTP_400_BAD_REQUEST)
    required_addr = ['full_name', 'phone', 'address', 'city', 'province_state', 'country', 'post_code']
    for field in required_addr:
        value = address_data.get(field, '')
        if not isinstance(value, str) or not value.strip():
            return Response({'error': f'{field} is required in address_data'},
                            status=status.HTTP_400_BAD_REQUEST)

    from General.models import Address as _Address
    for field in required_addr:
        limit = _Address._meta.get_field(field).max_length
        if limit and len(address_data[field].strip()) > limit:
            return Response({'error': f'{field} is too long'}, status=status.HTTP_400_BAD_REQUEST)
    if len(email) > 254:
        return Response({'error': 'Email is too long'}, status=status.HTTP_400_BAD_REQUEST)

    # A guest using the address of a blacklisted account is blocked too.
    if _email_is_blacklisted(email):
        return _blocked_response()

    checkout_version, protocol_error = _checkout_protocol(data)
    if protocol_error is not None:
        return protocol_error

    # Country from the shipping address, US/Canada only (see _checkout_country).
    country, country_error = _checkout_country(address_data['country'], posted_country)
    if country_error:
        return country_error

    if not all(_caller_owns_complete_set(request, cs_id) for cs_id in complete_set_ids):
        return Response(
            {'error': 'One or more complete sets do not belong to you'},
            status=status.HTTP_403_FORBIDDEN,
        )

    coupon = None
    if coupon_code:
        # customer=None — a coupon scoped to specific customers is correctly
        # rejected for guest checkout by _resolve_coupon.
        coupon, error = _resolve_coupon(coupon_code, None, email)
        if error:
            return error

    with transaction.atomic():
        # Step 0a (items) and 0b (this session's previous order) are collected
        # first and cancelled in ONE _cancel_orders call: PayPal is asked before
        # any lock is taken and the locks are taken once, in pk order. The
        # previous order is looked up only among guest orders (customer NULL),
        # already scoped to the one session-tracked order, so no age check.
        prev_order_id = request.session.get('guest_pending_order_id')
        cleanup_ids = set(
            OrderInfo.objects.filter(
                completeset__id__in=complete_set_ids,
                payment_status='UNPAID',
            ).exclude(order_status='CANCELED').values_list('pk', flat=True)
        )
        if prev_order_id:
            cleanup_ids |= set(
                OrderInfo.objects.filter(
                    pk=prev_order_id, customer__isnull=True, payment_status='UNPAID',
                ).exclude(order_status='CANCELED').values_list('pk', flat=True)
            )
        held = _cancel_orders(OrderInfo.objects.filter(pk__in=cleanup_ids),
                              allowed_customers={None})
        if prev_order_id and prev_order_id in held:
            # The session's earlier order may be paid or being paid. A new order
            # would replace it as the session's pending order and strand its
            # confirmation / release. Refuse, undo any cleanup done above, and
            # keep the pointer on the earlier order.
            transaction.set_rollback(True)
            return _payment_in_progress_response(held, {None})

        # Validate — locked, same reasoning as createPendingOrder above.
        locked_sets = list(
            CompleteSet.objects.select_for_update().filter(id__in=complete_set_ids).order_by("pk")
        )
        valid_sets = [
            cs for cs in locked_sets if cs.order_id is None and not cs.saved_for_later
        ]
        # Ownership judged again with the rows locked: a claim by another
        # account that landed after the first check revokes this request.
        if owned_complete_sets(request).filter(id__in=complete_set_ids).count() \
                != len(set(complete_set_ids)):
            transaction.set_rollback(True)
            return Response(
                {'error': 'One or more complete sets do not belong to you'},
                status=status.HTTP_403_FORBIDDEN,
            )
        if len(valid_sets) != len(complete_set_ids):
            transaction.set_rollback(True)
            if held and any(cs.order_id in held for cs in locked_sets):
                return _payment_in_progress_response(held, {None})
            return Response(
                {'error': 'One or more complete sets are invalid or already attached to an order'},
                status=status.HTTP_400_BAD_REQUEST)
        frame_problem = _frame_unavailable_response(valid_sets)
        if frame_problem is not None:
            return frame_problem

        # Create guest address (customer=None)
        addr = Address.objects.create(
            customer=None,
            full_name=address_data['full_name'].strip(),
            phone=address_data['phone'].strip(),
            address=address_data['address'].strip(),
            city=address_data['city'].strip(),
            province_state=address_data['province_state'].strip(),
            country=country,   # canonical: "United States" / "Canada"
            post_code=address_data['post_code'].strip(),
        )

        # Create OrderInfo with customer=None
        try:
            order = OrderInfo(
                customer=None,
                email=email,
                order_number=generate_order_number(),
                order_status='PROCESSING',
                payment_status='UNPAID',
                payment_type='paypal',
                paypal_checkout_version=checkout_version,
                address=addr,
                shipping_company=OrderService.normalize_shipping_method(
                    country, shipping_method),
                coupon_used=coupon,
                comment='',
                refound_status='',
                refound_amount=0,
                sub_total=0,
                shipping_cost=0,
                total_amount=0,
            )
            save_new_order(order)
        except Exception:
            logging.getLogger(__name__).exception('Could not create the pending order')
            transaction.set_rollback(True)
            return Response(GENERIC_ORDER_ERROR, status=status.HTTP_400_BAD_REQUEST)

        # Link complete sets
        CompleteSet.objects.filter(id__in=complete_set_ids).update(order=order)
        # Durable, stable owner of this pending order: the guest cart this
        # session names, written with the order (same transaction, pair rows
        # locked). A sign-in merge of that cart reads it under the same locks.
        guest_cart_ref = request.session.get('guest_cart_id')
        if guest_cart_ref:
            OrderInfo.objects.filter(pk=order.pk).update(guest_cart_ref=guest_cart_ref)

        refused = _reprice_linked_sets(complete_set_ids)
        if refused is not None:
            return refused

        # ── BOGO vs coupon ─────────────────────────────────────────────────────
        linked_sets_list = list(
            CompleteSet.objects
            .select_related('frame__product')
            .prefetch_related('frame__productPromotion')
            .filter(order=order)
        )
        quote, quote_error = _coupon_quote(
            coupon, None, linked_sets_list, country, shipping_method)
        if quote_error:
            # Undo the whole attempt (cancellations, address, order shell).
            transaction.set_rollback(True)
            return quote_error
        bogo, bogo_ids = quote.bogo, quote.bogo_ids
        coupon_saving = quote.coupon_saving
        applied_discount = quote.applied
        if coupon and applied_discount == 'bogo':
            order.coupon_used = None
            OrderInfo.objects.filter(pk=order.pk).update(coupon_used=None)

        # Calculate totals
        totals = OrderService.compute_checkout_totals(order, country, shipping_method)
        shipping_discount = totals['shipping_discount']
        order.sub_total = totals['sub_total']
        order.shipping_cost = totals['shipping_cost']
        order.customs_fee = totals['customs_fee']
        order.total_amount = totals['total_amount']

        OrderInfo.objects.filter(pk=order.pk).update(
            sub_total=order.sub_total,
            shipping_cost=order.shipping_cost,
            customs_fee=order.customs_fee,
            total_amount=order.total_amount,
        )

        if applied_discount == 'coupon':
            discount_amount = money(coupon_saving + Decimal(str(shipping_discount)))
        elif applied_discount == 'bogo':
            discount_amount = bogo
        else:
            discount_amount = Decimal('0')
        if discount_amount > 0:
            OrderInfo.objects.filter(pk=order.pk).update(discount=discount_amount)

    # Track in session for ownership. The order this one replaces is kept as a
    # "recent" session order when it may already be paid (a webhook can settle
    # it before its own tab confirms), so that tab's confirmation still works.
    if prev_order_id and prev_order_id != order.pk:
        if OrderInfo.objects.filter(pk=prev_order_id, customer__isnull=True).exclude(
                payment_status='UNPAID').exists():
            recent = [i for i in request.session.get('guest_recent_orders', [])
                      if i != prev_order_id]
            request.session['guest_recent_orders'] = (recent + [prev_order_id])[-5:]
    request.session['guest_pending_order_id'] = order.pk

    return Response({
        'order_id':           order.pk,
        'order_number':       order.order_number,
        'sub_total':          str(money(order.sub_total)),
        'shipping_cost':      str(money(order.shipping_cost)),
        'customs_fee':        str(money(order.customs_fee)),
        'total_amount':       str(money(order.total_amount)),
        'coupon_code':        order.coupon_used.code if order.coupon_used else None,
        'discount_amount':    str(discount_amount),
        'bogo_discount':      str(bogo),
        'bogo_free_item_ids': bogo_ids,
        'applied_discount':   applied_discount,
        'complete_set_ids':   sorted(cs.pk for cs in linked_sets_list),
        'paypal_checkout_version': checkout_version,
    }, status=status.HTTP_201_CREATED)


# ── Guest payment confirmation ────────────────────────────────────────────────

@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
def confirmPaymentGuest(request):
    """
    Record a completed PayPal payment for a guest order and mark it PAID.
    Ownership validated via session (guest_pending_order_id); the payment
    itself is validated against PayPal's own servers (see confirmPayment).
    """
    data             = request.data
    order_id         = data.get('order_id')
    paypal_order_id  = data.get('paypal_order_id', '')

    if not order_id:
        return Response({'error': 'order_id is required'}, status=status.HTTP_400_BAD_REQUEST)
    if not paypal_order_id:
        return Response({'error': 'paypal_order_id is required'}, status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(paypal_order_id, str):
        return Response({'error': 'Invalid paypal_order_id'}, status=status.HTTP_400_BAD_REQUEST)

    # Session-based ownership check
    session_order_id = request.session.get('guest_pending_order_id')
    recent_orders = request.session.get('guest_recent_orders') or []
    if session_order_id != order_id and order_id not in recent_orders:
        # A retry after a successful first confirm (the session was cleared
        # then): answer idempotently when it is the same, already-paid order.
        done = request.session.get('guest_completed_order') or {}
        paid = (OrderInfo.objects.filter(
            pk=order_id, customer=None, payment_status='PAID',
            order_number=done.get('order_number'),
            orderpayment__gateway_transaction_id=paypal_order_id).first()
            if done.get('order_number') else None)
        if paid is not None:
            return Response({'success': True, 'order_number': paid.order_number,
                             'email_sent': True, 'email_error': None},
                            status=status.HTTP_200_OK)
        return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)

    result = payments.settle_order_payment(
        {'pk': order_id, 'customer': None}, paypal_order_id,
        payment_response=data.get('payment_response'))
    if result.outcome != 'paid':
        # 'already_paid' (a double click) and 'review' answer from the order;
        # the session stays so the customer can retry the confirm safely.
        return Response(result.body, status=result.http_status)
    order = result.order

    # Remove paid items from guest cart + send the confirmation e-mail
    _log_blocked_frames_after_payment(order)
    email_sent, email_error = payments.finalize_paid_order(order)

    # Clean up session. The guest cart pointer is always kept: finalize_paid_order
    # took out only the paid pairs, and anything saved for later or added in
    # another tab (even while this request ran) must stay reachable. An empty
    # cart is harmless; the pointer goes on sign-in (merge) or logout.
    if session_order_id == order_id:
        request.session.pop('guest_pending_order_id', None)
    if order_id in recent_orders:
        request.session['guest_recent_orders'] = [i for i in recent_orders if i != order_id]
    request.session['guest_completed_order'] = {
        'order_number': order.order_number,
        'email': order.email,
    }

    return Response(
        {
            'success': True,
            'order_number': order.order_number,
            'email_sent': email_sent,
            'email_error': email_error,
        },
        status=status.HTTP_200_OK)


# ── Guest cancel pending order ────────────────────────────────────────────────

@api_view(['DELETE'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
def cancelPendingOrderGuest(request, order_id):
    """Cancel a guest's pending (UNPAID) order. Session-based ownership."""
    session_order_id = request.session.get('guest_pending_order_id')
    if session_order_id != order_id:
        return Response({'error': 'Pending order not found'}, status=status.HTTP_404_NOT_FOUND)

    try:
        order = OrderInfo.objects.get(pk=order_id, payment_status='UNPAID', customer=None)
    except OrderInfo.DoesNotExist:
        return Response({'error': 'Pending order not found'}, status=status.HTTP_404_NOT_FOUND)

    held = _cancel_orders(OrderInfo.objects.filter(pk=order.pk), allowed_customers={None})
    if held:
        return _payment_in_progress_response(held, {None})
    request.session.pop('guest_pending_order_id', None)

    return Response(status=status.HTTP_204_NO_CONTENT)


# ── Guest order lookup ────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([AllowAny])
def guestOrderLookup(request):
    """
    Look up a guest order by email + order_number.
    Returns limited order info (no sensitive data).
    """
    from django.core.cache import cache

    email = request.query_params.get('email', '').strip().lower()
    order_number = request.query_params.get('order_number', '').strip()

    if not email or not order_number:
        return Response({'error': 'email and order_number are required'},
                        status=status.HTTP_400_BAD_REQUEST)

    # Rate limit by IP
    ip = get_client_ip(request)
    rl_key = f'rl:guest_lookup:{ip}'
    count = cache.get(rl_key, 0)
    if count >= 10:
        return Response({'error': 'Too many attempts. Please try again later.'},
                        status=status.HTTP_429_TOO_MANY_REQUESTS)
    cache.set(rl_key, count + 1, 300)

    try:
        order = OrderInfo.objects.get(
            order_number=order_number, email__iexact=email, customer=None)
    except OrderInfo.DoesNotExist:
        return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)

    return Response({
        'order_number':   order.order_number,
        'order_status':   order.order_status,
        'payment_status': order.payment_status,
        'created_at':     order.created_at.isoformat(),
        'shipping_company': order.shipping_company,
    })


# ── Public order tracking (guests and signed-in customers alike) ─────────────

def _rate_limited(key, limit, window_seconds):
    """Fixed-window counter on the shared cache; True once `limit` hits are
    reached inside the window."""
    from django.core.cache import cache
    cache.add(key, 0, window_seconds)
    try:
        return cache.incr(key) > limit
    except ValueError:  # key expired between add() and incr()
        cache.set(key, 1, window_seconds)
        return False


@api_view(['POST'])
@authentication_classes([])   # public lookup: ignore any login session (and its CSRF check)
@permission_classes([AllowAny])
def trackOrder(request):
    """
    Order number + the email used on the order -> a customer-safe view of
    where it is. Works for guest and registered customers alike (proof of
    ownership is knowing both values). POST, not GET, so the email never
    lands in a URL or access log.
    """
    from .service.tracking import (
        STATUS_LABELS, build_timeline, carrier_tracking_url)

    order_number = str(request.data.get('order_number', '')).strip()
    email = str(request.data.get('email', '')).strip()
    if not order_number or not email:
        return Response({'error': 'Order number and email are required.'},
                        status=status.HTTP_400_BAD_REQUEST)

    ip = get_client_ip(request)
    if (_rate_limited(f'rl:track:ip:{ip}', 15, 300)
            or _rate_limited(f'rl:track:order:{ip}:{order_number.lower()}', 10, 900)):
        return Response({'error': 'Too many attempts. Please try again in a few minutes.'},
                        status=status.HTTP_429_TOO_MANY_REQUESTS)

    # Deliberately one generic "not found" for every miss (wrong number,
    # wrong email, or an order that was never paid for) — no hint about
    # which part didn't match.
    order = (
        OrderInfo.objects
        .filter(order_number__iexact=order_number, email__iexact=email)
        .exclude(payment_status__in=['UNPAID', 'NULL'])
        .exclude(order_status='NULL')
        .select_related('address')
        .order_by('-created_at')
        .first()
    )
    if order is None:
        return Response({'error': 'We could not find an order matching those details.'},
                        status=status.HTTP_404_NOT_FOUND)

    sets = (
        order.completeset_set
        .select_related('frame', 'frame__product', 'lens_type', 'function_path',
                        'tint_type', 'index_option', 'color_option', 'reader_strength')
        .prefetch_related('coatings', 'frame__productImage')
    )
    items = []
    for cs in sets:
        carousel = [i for i in cs.frame.productImage.all()
                    if i.image_type == 'carousel' and i.image]
        items.append({
            'name': cs.frame.product.name if cs.frame.product else cs.frame.sku,
            'color': cs.frame.color_display_name,
            'image': f'{settings.MEDIA_BASE_URL}{carousel[0].image.url}' if carousel else None,
            'lens_type': cs.lens_type.label if cs.lens_type else None,
            'options': [row['label'] for row in get_complete_set_line_items(cs)],
        })

    timeline = build_timeline(
        order.order_status, order.created_at,
        order.status_events.values_list('status', 'created_at'))
    for step in timeline['steps']:
        step['date'] = step['date'].isoformat() if step['date'] else None
    if timeline['terminal_date']:
        timeline['terminal_date'] = timeline['terminal_date'].isoformat()

    destination = ''
    if order.address:
        destination = ', '.join(
            part for part in (order.address.city, order.address.country) if part)

    return Response({
        'order_number': order.order_number,
        'status': order.order_status,
        'status_label': STATUS_LABELS.get(order.order_status, order.order_status.title()),
        'placed_at': order.created_at.isoformat(),
        'carrier': order.shipping_company,
        'tracking_number': order.tracking_number,
        'tracking_url': carrier_tracking_url(order.shipping_company, order.tracking_number),
        'destination': destination,
        'timeline': timeline,
        'items': items,
    })

