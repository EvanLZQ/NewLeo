"""Single source of truth for Buy-1-Get-1-Free (BOGO) eligibility.

Only optical frames (ProductInfo.category == 'optical') carrying the
canonical active 1+1 BOGO promotion qualify. Sunglasses and clip-on frames
are excluded from both the qualifying and the discounted (free) slots, even
if staff manually attach the BOGO promotion in admin.
"""
from django.db.models import Q

from .models import ProductInfo

BOGO_SLUG = 'buy_one_get_one_free'
BOGO_TYPE = '1+1'


def bogo_category_allowed(product):
    """True when *product* (ProductInfo) is allowed to participate in BOGO.

    Only optical products qualify. Sunglasses, clip-on frames, and orphan
    SKUs (product is None) are excluded. A missing or blank legacy category
    defaults to optical.
    """
    if product is None:
        return False
    if not hasattr(product, 'category'):
        return True
    category = product.category
    if category is None:
        return False
    norm = str(category).strip().lower()
    return norm == '' or norm == ProductInfo.CATEGORY_OPTICAL


def is_bogo_promotion(promo):
    """True when *promo* is the canonical active 1+1 BOGO promotion."""
    return bool(
        promo is not None
        and promo.slug == BOGO_SLUG
        and promo.is_active
        and promo.promo_type == BOGO_TYPE
    )


def is_bogo_promotion_record(promo):
    """True when *promo* represents a BOGO promotion row (for SKU stripping)."""
    return bool(
        promo is not None
        and (promo.slug == BOGO_SLUG or promo.promo_type == BOGO_TYPE)
    )


def is_bogo_eligible(frame):
    """True when *frame* (ProductInstance) is eligible for BOGO.

    Requires an optical parent product and the canonical active 1+1 BOGO
    promotion. Iterates frame.productPromotion.all() so callers that use
    select_related('frame__product') and prefetch_related('frame__productPromotion')
    pay zero extra DB queries.
    """
    if frame is None:
        return False
    if not bogo_category_allowed(getattr(frame, 'product', None)):
        return False
    for promo in frame.productPromotion.all():
        if is_bogo_promotion(promo):
            return True
    return False


def bogo_listing_q():
    """Q predicate for ProductInfo listing queries matching BOGO-eligible products.

    Requires an optical product (or blank legacy category) AND an online SKU
    carrying the canonical active 1+1 BOGO promotion on the same relation.
    """
    return Q(
        category__in=(ProductInfo.CATEGORY_OPTICAL, ''),
        productInstance__online=True,
        productInstance__productPromotion__slug=BOGO_SLUG,
        productInstance__productPromotion__is_active=True,
        productInstance__productPromotion__promo_type=BOGO_TYPE,
    )
