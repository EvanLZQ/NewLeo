"""Coupon eligibility + usage rules, shared by checkout and payment settlement.

Where each rule is enforced
---------------------------
* Order.views._resolve_coupon      -> check_coupon()      (before an order exists)
* Order.views (create pending /
  validate_coupon)                 -> check_min_order()   (needs the cart items)
* Order.payments.payable_state_problem
                                   -> recheck_order_coupon() (again right before
  PayPal opens: begin_paypal_attempt / attach_paypal_order)
* Order.payments.settle_order_payment
                                   -> claim_for_paid_order() (the ONLY place a
  use is counted: inside the atomic block that marks the order PAID)

Conventions
-----------
* "Today" is the calendar date in the SITE timezone (America/Toronto), never
  the UTC date. valid_from and expire_date are both inclusive.
* Minimum order amount base: the merchandise subtotal, i.e. the sum of the
  pairs' sub_totals (frame + lens + coatings + prism ...) BEFORE this coupon's
  own discount and excluding shipping and the customs fee.
* A use is counted per PAID order, keyed by customer account OR the normalised
  (trimmed, lower-case) order email.
"""
import zoneinfo
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

SITE_TZ = zoneinfo.ZoneInfo('America/Toronto')

GENERIC_MESSAGE = 'This coupon code is not valid for this order.'


def site_today(now=None):
    """Calendar date in the store's timezone."""
    return (now or timezone.now()).astimezone(SITE_TZ).date()


def normalize_email(value):
    return (value or '').strip().lower() if isinstance(value, str) else ''


class CouponRuleError(Exception):
    """A coupon cannot be used. `code` is machine-readable (the API's `code`),
    `message` is the English text, `extra` extra JSON fields."""

    def __init__(self, code, message, extra=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}


def _generic():
    return CouponRuleError('invalid_coupon', GENERIC_MESSAGE)


def personal_email(coupon):
    """Subscriber email a personal (welcome) coupon belongs to, else None."""
    sub = getattr(coupon, 'newsletter_subscriber', None)
    return normalize_email(sub.email) if sub is not None else None


def usage_counts(coupon, customer, email):
    """(total PAID uses, uses by this customer/email)."""
    from .models import CouponRedemption
    qs = CouponRedemption.objects.filter(coupon=coupon)
    total = qs.count()
    who = Q()
    if customer is not None and getattr(customer, 'pk', None):
        who |= Q(customer=customer)
    if email:
        who |= Q(email=email)
    mine = qs.filter(who).count() if who else 0
    return total, mine


def check_coupon(coupon, customer, email, now=None):
    """Raise CouponRuleError unless `coupon` may be used by this customer/email
    right now. `email` is the order email (None = unknown, e.g. a preview
    without one). Does not look at the cart (see check_min_order)."""
    owner = personal_email(coupon)
    if owner is not None and email is not None and email != owner:
        # Somebody else's personal code: same answer as an unknown code.
        raise _generic()

    today = site_today(now)
    if coupon.valid_from and today < coupon.valid_from:
        raise CouponRuleError(
            'coupon_not_started', 'This coupon is not valid yet.',
            {'valid_from': coupon.valid_from.isoformat()})
    if coupon.expire_date and today > coupon.expire_date:
        raise CouponRuleError('coupon_expired', 'This coupon has expired.')

    if coupon.usage_limit_total is not None or coupon.usage_limit_per_customer is not None:
        total, mine = usage_counts(coupon, customer, email)
        if coupon.usage_limit_total is not None and total >= coupon.usage_limit_total:
            raise CouponRuleError(
                'coupon_used_up', 'This coupon has already been used.')
        if (coupon.usage_limit_per_customer is not None
                and mine >= coupon.usage_limit_per_customer):
            raise CouponRuleError(
                'coupon_already_used', 'You have already used this coupon.')


def merchandise_total(complete_sets):
    return sum((Decimal(str(cs.sub_total)) for cs in complete_sets), Decimal('0'))


def check_min_order(coupon, complete_sets):
    """Raise CouponRuleError when the cart is below the coupon's minimum."""
    minimum = coupon.min_order_amount
    if minimum is None or minimum <= 0:
        return
    if merchandise_total(complete_sets) < Decimal(str(minimum)):
        raise CouponRuleError(
            'coupon_min_order',
            'A minimum order of $%s is required for this coupon.' % minimum,
            {'min_order_amount': str(minimum)})


def claim_for_paid_order(order):
    """Count this order's coupon use. Call inside the transaction that marks
    the order PAID, after the order row is locked.

    Returns None when counted (or nothing to count) and a problem string when
    the limit is already used up -- the caller then routes the order to the
    needs_review path (the payment is already recorded, never refused)."""
    from .models import Coupon, CouponRedemption
    if not order.coupon_used_id:
        return None
    if CouponRedemption.objects.filter(order=order).exists():
        return None  # idempotent
    # Lock the coupon so concurrent settlements of orders holding the same
    # code are serialised and cannot both take the last use.
    coupon = Coupon.objects.select_for_update().get(pk=order.coupon_used_id)
    email = normalize_email(order.email)
    customer = order.customer
    if coupon.usage_limit_total is not None or coupon.usage_limit_per_customer is not None:
        total, mine = usage_counts(coupon, customer, email)
        if coupon.usage_limit_total is not None and total >= coupon.usage_limit_total:
            return 'coupon %s usage limit already reached by another paid order' % coupon.code
        if (coupon.usage_limit_per_customer is not None
                and mine >= coupon.usage_limit_per_customer):
            return 'coupon %s per-customer usage limit already reached' % coupon.code
    CouponRedemption.objects.create(
        coupon=coupon, order=order, email=email, customer=customer,
        discount_amount=order.discount or 0)
    return None


def recheck_order_coupon(order, now=None):
    """Re-run the coupon rules for an already-created pending ``order`` right
    before PayPal is opened (the code may have expired, been switched off or
    been used up since checkout began). Raises CouponRuleError; does nothing
    when the order carries no coupon. NOT a reservation: two orders can both
    pass this, so ``claim_for_paid_order`` stays the final authority and a
    payment that loses that race is sent to staff review."""
    from Order.models import CompleteSet
    coupon = order.coupon_used
    if coupon is None:
        return
    if not coupon.online:
        raise _generic()
    if coupon.valid_customer.exists():
        customer = order.customer
        if customer is None or not coupon.valid_customer.filter(pk=customer.pk).exists():
            raise _generic()
    check_coupon(coupon, order.customer, normalize_email(order.email), now)
    check_min_order(coupon, CompleteSet.objects.filter(order=order))
