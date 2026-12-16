"""Release a visitor's OWN abandoned, unpaid checkout so its pairs come back
to the cart (audit C03 follow-up).

A pair attached to an UNPAID order is held out of the cart page and checkout.
The only automatic clean-up of such an order ran inside create_pending, which a
cart holding nothing but held pairs can never reach, so the hold never ended.
This runs when the visitor's cart is read and uses the SAME age rule as that
clean-up (``PENDING_ORDER_EXPIRY``), with these extra conditions so that it can
never touch a payment that may be real:

  * the order has no PayPal order id (the PayPal button never created one),
  * it has no recorded payment and is not in manual review,
  * it is still UNPAID and not CANCELED,

all re-checked under a row lock (attaching a PayPal id and settling take the
same lock), and the cancel itself is a conditional update. No PayPal call is
made, so nothing here waits on the network while holding a lock.
"""
import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import CompleteSet, OrderInfo, OrderPayment

logger = logging.getLogger(__name__)


def release_stale_holds(customer=None, session_order_id=None):
    """Cancel this visitor's own stale unpaid holds. ``customer`` is the signed-in
    CustomerInfo (or None); ``session_order_id`` is the session's guest pending
    order (a hold made before signing in). Returns the released order ids."""
    from .views import PENDING_ORDER_EXPIRY   # one rule, defined once

    own = Q(pk__in=[])
    if customer is not None:
        own = Q(customer=customer)
    if session_order_id:
        own |= Q(pk=session_order_id, customer__isnull=True)
    cutoff = timezone.now() - PENDING_ORDER_EXPIRY
    candidates = list(
        OrderInfo.objects.filter(
            own, payment_status='UNPAID', paypal_order_id='', created_at__lt=cutoff,
        ).exclude(order_status='CANCELED').values_list('pk', flat=True)
    )
    if not candidates:
        return []

    released = []
    with transaction.atomic():
        for order in OrderInfo.objects.select_for_update().filter(pk__in=candidates).order_by('pk'):
            if (order.payment_status != 'UNPAID' or order.order_status == 'CANCELED'
                    or order.paypal_order_id or order.needs_review
                    or order.created_at >= cutoff
                    or OrderPayment.objects.filter(order=order).exists()):
                continue
            released.append(order.pk)
        if released:
            CompleteSet.objects.filter(order_id__in=released).update(order=None)
            OrderInfo.objects.filter(
                pk__in=released, payment_status='UNPAID', paypal_order_id='',
            ).update(order_status='CANCELED')
    if released:
        logger.info('Released stale unpaid holds %s', released)
    return released
