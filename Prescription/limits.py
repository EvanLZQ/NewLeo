"""Cap on how many prescriptions one customer can keep (Dec 2026 review).

The cap applies to every row owned by the account (signed in) or by the
signed-out browser's guest token(s). Guest prescriptions live on the server
too (see Order/ownership.py), so the cap is enforced here for both, not just
in the storefront.
"""
from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework import status
from rest_framework.response import Response

from .models import PrescriptionInfo

MAX_SAVED_PRESCRIPTIONS = 9
LIMIT_CODE = 'prescription_limit_reached'
LIMIT_MESSAGE = (
    f"You can save up to {MAX_SAVED_PRESCRIPTIONS} prescriptions. "
    "Please delete one to save a new one."
)


def _owned_qs(request):
    from Order.ownership import get_guest_tokens
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated:
        return PrescriptionInfo.objects.filter(customer=user, archived_at__isnull=True)
    tokens = get_guest_tokens(request)
    if not tokens:
        return PrescriptionInfo.objects.none()
    return PrescriptionInfo.objects.filter(
        customer__isnull=True, guest_token__in=tokens, archived_at__isnull=True)


def saved_count(request):
    return _owned_qs(request).count()


def limit_response():
    return Response(
        {'error': LIMIT_MESSAGE, 'code': LIMIT_CODE, 'limit': MAX_SAVED_PRESCRIPTIONS},
        status=status.HTTP_400_BAD_REQUEST,
    )


def create_with_cap(request, serializer, **save_kwargs):
    """Save ``serializer`` unless the owner is at the cap. Returns the
    Response to send. Signed-in callers are serialised per account (row lock
    on the customer) so two parallel POSTs cannot both take the last slot."""
    def _do():
        if saved_count(request) >= MAX_SAVED_PRESCRIPTIONS:
            return limit_response()
        serializer.save(**save_kwargs)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    user = getattr(request, 'user', None)
    with transaction.atomic():
        if user is not None and user.is_authenticated:
            get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        else:
            _lock_guest(request)
        return _do()


def _lock_guest(request):
    """Serialise a signed-out browser's creates (there is no row to lock):
    a transaction-scoped Postgres advisory lock on its guest token. Other
    databases (SQLite in a dev setup) have no such lock and skip it."""
    from django.db import connection
    from Order.ownership import get_guest_tokens
    if connection.vendor != 'postgresql':
        return
    tokens = sorted(get_guest_tokens(request))
    if not tokens:
        return
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', ['rx:' + tokens[0]])
