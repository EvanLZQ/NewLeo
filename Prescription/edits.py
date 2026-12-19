"""Editing a saved prescription without rewriting history.

A prescription that a PLACED order points at is what the lab was told to make
and what the customer was shown. Editing it in place silently changed both
(and, for a power the price sheet prices differently, the price basis too).

Rules for PATCH /api/prescriptions/<id>:

* Used by no order, or only by carts: edit in place, exactly as before.
* Used by an item on a still-UNPAID pending checkout: that checkout is over
  (the same rule as editing the item itself), so it is cancelled first; if a
  PayPal payment may be in flight -> 409 and nothing changes.
* Used by an item on a PLACED order (paid / under review): copy-on-write. The
  edit goes to a NEW prescription (nickname and all), cart items that used the
  old one are moved to the new one, and the old row is archived (it stays on
  the placed order, hidden from lists and the 9-prescription cap). The response
  is the new prescription, so for the customer "edit" looks the same and their
  saved-list size does not change; only the id differs.
"""
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from .models import PrescriptionInfo
from .serializer import PrescriptionSerializer


def _clone(prescription):
    """An unarchived copy of the row (same owner) with its prism rows."""
    prisms = list(prescription.prism.all())
    clone = PrescriptionInfo.objects.get(pk=prescription.pk)
    clone.pk = None
    clone.id = None
    clone.archived_at = None
    clone._state.adding = True
    clone.save()
    for prism in prisms:
        prism.pk = None
        prism.id = None
        prism.prescription = clone
        prism.save()
    return clone


def patch_prescription(prescription, data):
    from Order.models import CompleteSet
    from Order.payments import order_is_placed
    from Order.views import _cancel_orders, _payment_in_progress_response
    from Order.models import OrderInfo

    serializer = PrescriptionSerializer(prescription, data=data, partial=True)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        items = list(CompleteSet.objects.select_related('order').filter(
            prescription=prescription, order__isnull=False))
        placed = [cs for cs in items if order_is_placed(cs.order)]
        pending_order_ids = {cs.order_id for cs in items if not order_is_placed(cs.order)}

        if pending_order_ids:
            # Editing what an unpaid checkout contains ends that checkout.
            # Shared cancellation policy: an order with a payment attempt, a
            # PayPal id, a payment record, or a legacy/unclassified checkout is
            # never cancelled here; the edit is refused (409) instead.
            held = _cancel_orders(OrderInfo.objects.filter(pk__in=pending_order_ids))
            if held:
                transaction.set_rollback(True)
                return _payment_in_progress_response(held)

        if not placed:
            serializer.save()
            return Response(serializer.data)

        clone = _clone(prescription)
        updated = PrescriptionSerializer(clone, data=data, partial=True)
        updated.is_valid(raise_exception=True)
        updated.save()
        # Everything that is not part of a placed order follows the edit.
        placed_ids = [cs.pk for cs in placed]
        CompleteSet.objects.filter(prescription=prescription).exclude(
            pk__in=placed_ids).update(prescription=clone)
        prescription.archived_at = timezone.now()
        prescription.save(update_fields=['archived_at', 'updated_at'])
        return Response(updated.data)
