from django.utils.text import slugify


def generate_unique_slug(sku: str, exclude_pk=None) -> str:
    """Generate a unique slug for a ProductInstance from its SKU.

    Mirrors the logic in Product/services/product_import/plan.py _Builder._slug().
    Uses lazy import to avoid circular dependency with models.py.
    """
    from Product.models import ProductInstance  # noqa: PLC0415

    base = slugify(sku) or sku.lower()
    qs = ProductInstance.objects.filter(slug__startswith=base)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    taken = set(qs.values_list('slug', flat=True))
    slug, n = base, 2
    while slug in taken:
        slug = f'{base}-{n}'
        n += 1
    return slug


def generate_unique_slug_batch(sku: str, taken_slugs: set) -> str:
    """Generate a unique slug during batch creation.

    taken_slugs is an in-memory set that tracks slugs already assigned within
    the current batch (before they are committed to the database). The caller
    must add the returned slug to taken_slugs.
    """
    from Product.models import ProductInstance  # noqa: PLC0415

    base = slugify(sku) or sku.lower()
    db_taken = set(
        ProductInstance.objects.filter(slug__startswith=base)
        .values_list('slug', flat=True)
    )
    all_taken = db_taken | taken_slugs
    slug, n = base, 2
    while slug in all_taken:
        slug = f'{base}-{n}'
        n += 1
    taken_slugs.add(slug)
    return slug
