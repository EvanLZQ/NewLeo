"""Single source of truth for Buy-1-Get-1-Free (BOGO) eligibility.

Only optical frames (ProductInfo.category == 'optical') carrying the
canonical active 1+1 BOGO promotion qualify. Sunglasses and clip-on frames
are excluded from both the qualifying and the discounted (free) slots, even
if staff manually attach the BOGO promotion in admin.
"""
from django.db.models import Exists, OuterRef, Q

from .models import ProductInfo, ProductPromotion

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


def promotion_listing_q(promo_slugs):
    """Q predicate for ProductInfo listing queries filtered by Promotion slugs.

    Aligns listing visibility with ProductInstanceSerializer:
    - Canonical BOGO_SLUG uses bogo_listing_q() (optical + active 1+1).
    - Non-canonical slugs with promo_type == '1+1' match optical products only,
      matching is_bogo_promotion_record() which strips 1+1 rows on excluded
      categories during serialization.
    - Non-1+1 active promotions match any category with an online SKU carrying
      that promotion (per-promotion Exists so an unrelated 1+1 promo on the
      same excluded product never hides a valid non-BOGO promo).
    """
    slugs = [promo_slugs] if isinstance(promo_slugs, str) else list(promo_slugs)
    if not slugs:
        return None
    other_slugs = [s for s in slugs if s != BOGO_SLUG]
    promo_q = None
    if BOGO_SLUG in slugs:
        promo_q = bogo_listing_q()
    if other_slugs:
        optical_other_q = Q(
            category__in=(ProductInfo.CATEGORY_OPTICAL, ''),
        ) & Q(Exists(
            ProductPromotion.objects.filter(
                productInstance__product_id=OuterRef('pk'),
                productInstance__online=True,
                slug__in=other_slugs,
                is_active=True,
            )
        ))
        non_bogo_other_q = Q(Exists(
            ProductPromotion.objects.filter(
                productInstance__product_id=OuterRef('pk'),
                productInstance__online=True,
                slug__in=other_slugs,
                is_active=True,
            ).exclude(promo_type=BOGO_TYPE)
        ))
        other_q = optical_other_q | non_bogo_other_q
        promo_q = other_q if promo_q is None else (promo_q | other_q)
    return promo_q
