"""Can a frame (SKU) be sold right now? (round 5, #5)

Rule: a SKU that is not ``online`` or has ``stock <= 0`` cannot be added to a
cart or checked out. Quantity is always 1 per pair, so "stock >= 1" is the
whole test. Stock is not reserved or decremented here.

``settings.FRAME_STOCK_ENFORCED`` (default True) switches the stock part off
(``online`` is always enforced).
"""
from django.conf import settings

OFFLINE = 'offline'
OUT_OF_STOCK = 'out_of_stock'

MESSAGES = {
    OFFLINE: 'This frame is currently unavailable.',
    OUT_OF_STOCK: 'This frame is sold out.',
}


def frame_block_reason(frame):
    """None when sellable, else 'offline' or 'out_of_stock'."""
    if frame is None:
        return OFFLINE
    if not frame.online:
        return OFFLINE
    if getattr(settings, 'FRAME_STOCK_ENFORCED', True) and (frame.stock or 0) <= 0:
        return OUT_OF_STOCK
    return None


def frame_unavailable_body(frame, reason=None):
    reason = reason or frame_block_reason(frame)
    return {
        'code': 'frame_unavailable',
        'reason': reason,
        'sku': frame.sku,
        'error': MESSAGES.get(reason, MESSAGES[OFFLINE]),
    }


def cart_item_blocked(complete_set):
    """One predicate for "this open cart pair cannot be bought": its lens is
    not offered any more, or its frame cannot be sold. Shared by the BOGO
    pairing (#C18) so totals, BOGO and notices agree."""
    from lens_workflow.pricing import LensNotOffered
    from Order.service.order_service import OrderService
    if frame_block_reason(complete_set.frame):
        return True
    try:
        OrderService.calculate_complete_set_sub_total(complete_set)
    except LensNotOffered:
        return True
    return False


def blocked_items(complete_sets):
    """[{'id','sku','reason'}] for pairs whose frame cannot be sold."""
    out = []
    for cs in complete_sets:
        reason = frame_block_reason(cs.frame)
        if reason:
            out.append({'id': cs.id, 'sku': cs.frame.sku, 'reason': reason})
    return out


def blocked_items_body(items):
    reason = items[0]['reason'] if items else OFFLINE
    return {
        'code': 'frame_unavailable',
        'reason': reason,
        'sku': items[0]['sku'] if items else None,
        'items': items,
        'error': 'One of the frames in your cart is no longer available. '
                 'Please remove it to continue.',
    }
