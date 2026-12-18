"""Who may pay for / look at an order through the Oceanpayment endpoints.

Same rules as the PayPal attempt endpoints (Order.views.paypalAttemptStatus / ...Guest), kept
here because Order/views.py is not edited by this change:

* signed in: the account's own orders, or an UNPAID guest order whose items the sign-in merge
  recovered for this account (``completeset__created_by``);
* signed out: only the session's own pending / recent guest orders.
"""
from django.db.models import Q


def owned_orders_q(request):
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated:
        return (Q(customer=user)
                | Q(customer__isnull=True, payment_status='UNPAID', completeset__created_by=user))
    session = getattr(request, 'session', None)
    ids = []
    if session is not None:
        pending = session.get('guest_pending_order_id')
        ids = [i for i in [pending] + list(session.get('guest_recent_orders') or [])
               if isinstance(i, int)]
    return Q(customer__isnull=True, pk__in=ids)
