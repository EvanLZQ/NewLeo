"""Who may review what.

Rule (documented in REPORT.md):
  A review is allowed for a product model (ProductInfo) when there is an
  order item (Order.CompleteSet) whose frame is a colour of that model, on an
  order that is PAID and whose order_status is DELIVERED or COMPLETE.
  Delivery is tracked per order (staff set it in admin), so "the item was
  delivered" = "its order was delivered".

  * Signed-in path: the order must be linked to the account
    (OrderInfo.customer). Guest orders that merely share the email are NOT
    counted — account emails are not verified, so matching on email would let
    anyone who signs up with a buyer's address review for them.
  * Guest / email path: the invitation link (Review/invites.py) for that
    specific order — whoever holds the link received the order email.

Uniqueness: one verified review per product model per account (or per guest
email when the order has no account). A buyer who orders the same frame
twice edits their one review.
"""
from dataclasses import dataclass
from typing import Optional

from Order.models import CompleteSet
from Product.models import ProductReview

DELIVERED_STATUSES = ('DELIVERED', 'COMPLETE')
CLOSED_STATUSES = ('CANCELED', 'REFUND')

REASON_OK = 'ok'
REASON_ALREADY_REVIEWED = 'already_reviewed'
REASON_LOGIN_REQUIRED = 'login_required'
REASON_NOT_DELIVERED = 'not_delivered'
REASON_NOT_PURCHASED = 'not_purchased'


def delivered_items():
    """Order items that qualify for a review (any buyer)."""
    return (CompleteSet.objects
            .filter(order__payment_status='PAID',
                    order__order_status__in=DELIVERED_STATUSES,
                    frame__product__isnull=False)
            .select_related('order', 'frame', 'frame__product'))


def account_delivered_items(user, product=None):
    qs = delivered_items().filter(order__customer=user)
    if product is not None:
        qs = qs.filter(frame__product=product)
    return qs.order_by('-order__created_at', '-id')


def order_delivered_items(order):
    if order.payment_status != 'PAID' or order.order_status not in DELIVERED_STATUSES:
        return CompleteSet.objects.none()
    return delivered_items().filter(order=order).order_by('id')


def existing_review(product, *, customer=None, email=''):
    """The buyer's own verified review of this model, if any."""
    qs = ProductReview.objects.filter(product=product, verified_buyer=True)
    if customer is not None:
        return qs.filter(customer=customer).first()
    if not email:
        return None
    return qs.filter(customer__isnull=True, reviewer_email=email.lower()).first()


def review_owner_for_order(order):
    """(customer, email) a review written via this order is filed under."""
    if order.customer_id:
        return order.customer, (order.customer.username or order.email or '').lower()
    return None, (order.email or '').lower()


@dataclass
class Eligibility:
    eligible: bool
    reason: str
    order_item: Optional[CompleteSet] = None
    review: Optional[ProductReview] = None


def check_account(user, product):
    if not user or not user.is_authenticated:
        return Eligibility(False, REASON_LOGIN_REQUIRED)
    review = existing_review(product, customer=user)
    if review is not None:
        # Their own review: always editable (resubmission rule).
        return Eligibility(True, REASON_ALREADY_REVIEWED, review.order_item, review)
    item = account_delivered_items(user, product).first()
    if item is not None:
        return Eligibility(True, REASON_OK, item)
    on_the_way = (CompleteSet.objects
                  .filter(order__customer=user, order__payment_status='PAID', frame__product=product)
                  .exclude(order__order_status__in=DELIVERED_STATUSES + CLOSED_STATUSES)
                  .exists())
    if on_the_way:
        return Eligibility(False, REASON_NOT_DELIVERED)
    return Eligibility(False, REASON_NOT_PURCHASED)


def display_name_for(customer=None, order=None):
    """Public reviewer name: "Edward L." / "Edward", else a neutral label."""
    first = last = ''
    if customer is not None:
        first, last = (customer.first_name or '').strip(), (customer.last_name or '').strip()
    if not first and order is not None and order.address_id:
        parts = (order.address.full_name or '').split()
        if parts:
            first, last = parts[0], (parts[-1] if len(parts) > 1 else '')
    if not first:
        return 'Eyelovewear customer'
    first = first[:40]
    return f'{first} {last[0].upper()}.' if last else first
