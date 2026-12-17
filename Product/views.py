from django.shortcuts import render
from rest_framework.response import Response
from rest_framework.decorators import api_view
from django.db.models import Q
from django.core.paginator import Paginator
import logging
import random

from .models import *  # noqa: F403
from .models import ProductInfo
from .serializer import *


# Largest page a client may ask for with ?number= (the storefront asks for 30).
MAX_PAGE_SIZE = 100


def _page_size(raw, default):
    try:
        size = int(raw)
    except (TypeError, ValueError):
        return default
    if size <= 0:
        return default
    return min(size, MAX_PAGE_SIZE)


@api_view(['GET'])
def getProducts(request):
    products = (
        ProductInfo.objects.filter(
            Q(productInstance__isnull=False) & Q(productInstance__online=True)
        )
        # 外键
        .select_related('supplier')
        # 一对多 / 多对多
        .prefetch_related(*storefront_prefetches())
        .distinct()
    )
    serializer = ProductSerializer(products, many=True)
    return Response(serializer.data)


def _parse_category_param(raw):
    if not raw:
        return []
    return [part.strip() for part in str(raw).split(',') if part.strip()]


@api_view(['GET'])
def getPageProducts(request):
    # 从前端 query string 获取可选参数
    exclude = request.GET.get('exclude', None)   # 需要排除的型号
    tag = request.GET.get('tag', None)           # 标签筛选
    categories = _parse_category_param(request.GET.get('category'))

    # 基础查询：只取有实例（productInstance）且实例标记为 online 的产品
    products = (
        ProductInfo.objects.filter(
            Q(productInstance__isnull=False) & Q(productInstance__online=True)
        )
        # select_related：用于一对一/多对一关系（例如 supplier），避免 N+1 查询
        .select_related('supplier')
        # prefetch_related：用于一对多/多对多关系，提前把相关数据取出来，避免序列化时反复查数据库
        .prefetch_related(*storefront_prefetches())
        .distinct()  # 防止因多对多或连接关系导致重复数据
        # DISTINCT without an ORDER BY returns rows in no defined order, so
        # page 2 could repeat or skip products. id is the stable default.
        .order_by('id')
    )

    # 按需排除某个型号
    if exclude:
        products = products.exclude(model_number=exclude)

    # 按需筛选商品分类（不传则默认返回全部，保持现有页面行为不变）
    if categories:
        products = products.filter(category__in=categories)

    # 获取分页大小（默认 8 个产品）
    number_of_page = _page_size(request.GET.get('number', 8), 8)

    # Home-page shelves: ?ordering=newest (most recently added first) or
    # ?ordering=random. With ?fallback=random, a tag nobody has been
    # tagged with yet (e.g. "best_sellers" before staff add it in admin)
    # shows a random pick of the catalog instead of an empty shelf.
    ordering = request.GET.get('ordering')
    fallback = request.GET.get('fallback')

    # 按需筛选标签
    if tag:
        tagged = products.filter(productTag__name=tag)
        if fallback == 'random' and not tagged.exists():
            ordering = 'random'
        else:
            products = tagged

    if ordering == 'newest':
        products = products.order_by('-created_at', '-id')
    elif ordering == 'random':
        # Picked in Python: SELECT DISTINCT can't ORDER BY RANDOM() on
        # PostgreSQL, and a shelf is a handful of rows anyway.
        ids = list(products.values_list('id', flat=True))
        picked = random.sample(ids, min(len(ids), number_of_page))
        products = products.filter(id__in=picked)

    # 创建分页器
    paginator = Paginator(products, number_of_page)

    # 获取当前页码（默认为第 1 页）
    try:
        page_number = int(request.GET.get('page', 1))
    except (ValueError, TypeError):
        page_number = 1

    # 如果页码超出范围，则返回空结果
    if page_number > paginator.num_pages or page_number < 1:
        return Response({
            'results': [],
            'total_count': paginator.count,
            'total_pages': paginator.num_pages,
            'current_page': page_number,
        })

    # 获取对应页的数据
    page_obj = paginator.get_page(page_number)

    # 序列化分页结果
    serializer = ProductSerializer(page_obj, many=True)

    return Response({
        'results': serializer.data,
        'total_count': paginator.count,
        'total_pages': paginator.num_pages,
        'current_page': page_number,
    })


@api_view(['GET'])
def getProduct(request, sku):
    try:
        product_instance = ProductInstance.objects.get(sku=sku)
    except ProductInstance.DoesNotExist:
        return Response({'error': 'Product not found'}, status=404)
    serializer = ProductInstanceSerializer(product_instance)
    return Response(serializer.data)


@api_view(['GET'])
def getModel(request, model):
    # model_number is not unique (a re-imported model keeps its old, offline
    # record); current() picks the one the storefront should show.
    product = ProductInfo.objects.current(model)
    if product is None:
        return Response({'error': 'Product not found'}, status=404)
    serializer = ProductSerializer(product, many=False)
    return Response(serializer.data)


@api_view(['GET'])
def getModelUsingSku(request, sku):
    try:
        product_instance = ProductInstance.objects.get(sku=sku)
        product = ProductInfo.objects.get(id=product_instance.product_id)
    except (ProductInstance.DoesNotExist, ProductInfo.DoesNotExist):
        return Response({'error': 'Product not found'}, status=404)
    serializer = SKUtoModelSerializer(product, many=False)
    return Response(serializer.data)


@api_view(['GET'])
def filterProduct(request):
    products = (
        ProductInfo.objects.filter(
            Q(productInstance__isnull=False) & Q(productInstance__online=True)
        )
        .select_related('supplier')
        .prefetch_related(*storefront_prefetches())
        .distinct()
    )

    filter_object = request.query_params.get('filter', None)
    if filter_object:
        import json
        try:
            filter_dict = json.loads(filter_object)
        except (json.JSONDecodeError, ValueError):
            return Response({'error': 'Invalid filter format'}, status=400)

        # Every dimension below is applied as its OWN .filter() call, not
        # folded into one big combined Q. Tag-based dimensions (Shape,
        # Material, Usage, Occasion, Collection) all match through the same
        # multi-valued productTag relation — within a single .filter()
        # call Django requires every condition on a multi-valued relation
        # to be satisfied by the *same* related row, so one combined Q
        # asked for a single tag that is simultaneously, say, "Round" and
        # "Metal(Alloy)" — impossible, so any two tag facets together
        # always returned 0 results (verified live: Shape=Round 7,
        # Material=Metal(Alloy) 9, both together 0). Separate .filter()
        # calls each get their own join, so facets AND across dimensions
        # (and OR within one dimension, via __in) the way the UI implies.
        colors = filter_dict.get('Color', [])
        if colors:
            products = products.filter(productInstance__color_display_name__in=colors)

        genders = filter_dict.get('Gender', [])
        if genders:
            products = products.filter(gender__in=genders)

        sizes = filter_dict.get('Size', [])
        if sizes:
            products = products.filter(letter_size__in=sizes)

        rims = filter_dict.get('Rim', [])
        if rims:
            products = products.filter(frame_style__in=rims)

        search = filter_dict.get('Search', None)
        # The storefront sends every facet as a list, Search included
        # (["round"]); matching against the list itself searched for the text
        # "['round']" and always returned nothing.
        if isinstance(search, (list, tuple)):
            search = ' '.join(str(v) for v in search if v is not None)
        search = (search or '').strip() if isinstance(search, str) else ''
        if search:
            products = products.filter(
                Q(name__icontains=search) | Q(model_number__icontains=search))

        for key in ('Shape', 'Material', 'Occasion', 'Collection'):
            values = filter_dict.get(key, [])
            if values:
                products = products.filter(productTag__name__in=values)

        # Usage (Sunglasses/Driving/Reading/Progressive/Photochromic/...)
        # is matched against tags in the "Usage" category only — a
        # same-named tag in another category (e.g. a Collection called
        # "Reading") must not make a frame show up under Usage. Both
        # conditions sit in one .filter() on purpose here: they have to
        # hold on the same tag row.
        usages = filter_dict.get('Usage', [])
        if usages:
            products = products.filter(
                productTag__category='Usage', productTag__name__in=usages)

        # Matches by ProductPromotion.slug — e.g. "buy_one_get_one_free".
        # Separate from tags: promotions are their own model, attached to
        # ProductInstance (not ProductInfo) via a M2M.
        # BOGO requires an optical parent product + active canonical 1+1 promo
        # on the same online SKU; other promotions keep existing active-slug rules.
        promotions = filter_dict.get('Promotion', [])
        if promotions:
            from .bogo import BOGO_SLUG, bogo_listing_q
            promo_slugs = [promotions] if isinstance(promotions, str) else list(promotions)
            other_slugs = [s for s in promo_slugs if s != BOGO_SLUG]
            promo_q = None
            if BOGO_SLUG in promo_slugs:
                promo_q = bogo_listing_q()
            if other_slugs:
                other_q = Q(
                    productInstance__online=True,
                    productInstance__productPromotion__slug__in=other_slugs,
                    productInstance__productPromotion__is_active=True,
                )
                promo_q = other_q if promo_q is None else (promo_q | other_q)
            if promo_q is not None:
                products = products.filter(promo_q)

        filter_categories = filter_dict.get('Category', [])
        if filter_categories:
            products = products.filter(category__in=filter_categories)

        products = products.distinct()

    query_categories = _parse_category_param(request.GET.get('category'))
    if query_categories:
        products = products.filter(category__in=query_categories)

    # Price range filter (applied after all facets, before sort and pagination)
    from decimal import Decimal, InvalidOperation
    min_price = request.GET.get('min_price')
    max_price = request.GET.get('max_price')
    if min_price:
        try:
            products = products.filter(price__gte=Decimal(min_price))
        except (InvalidOperation, ValueError):
            return Response({'error': 'Invalid min_price: must be a number.'}, status=400)
    if max_price:
        try:
            products = products.filter(price__lte=Decimal(max_price))
        except (InvalidOperation, ValueError):
            return Response({'error': 'Invalid max_price: must be a number.'}, status=400)

    # Sort (safe: ProductInfo own fields only, compatible with DISTINCT)
    sort = request.GET.get('sort')
    if sort == 'price_asc':
        products = products.order_by('price', 'id')
    elif sort == 'price_desc':
        products = products.order_by('-price', 'id')
    elif sort == 'newest':
        products = products.order_by('-created_at', '-id')
    else:
        # Unknown or absent sort: DISTINCT has no inherent order, so pin one
        # (otherwise pagination can repeat or skip rows between pages).
        products = products.order_by('id')

    # Pagination
    number_of_page = _page_size(request.GET.get('number', 30), 30)

    paginator = Paginator(products, number_of_page)

    try:
        page_number = int(request.GET.get('page', 1))
    except (ValueError, TypeError):
        page_number = 1

    if page_number < 1:
        page_number = 1
    if page_number > paginator.num_pages:
        page_number = paginator.num_pages

    page_obj = paginator.get_page(page_number)
    serializer = ProductSerializer(page_obj, many=True)

    return Response({
        'results': serializer.data,
        'total_count': paginator.count,
        'total_pages': paginator.num_pages,
        'current_page': page_number,
    })


@api_view(['GET'])
def getProductPromotions(request):
    promotions = ProductPromotion.objects.filter(is_active=True)
    serializer = ProductPromotionSerializer(promotions, many=True)
    return Response(serializer.data)


@api_view(['GET'])
def getAllColorNames(request):
    try:
        distinct_colors = ProductInstance.objects.values_list(
            'color_display_name', flat=True).distinct()
        return Response(list(distinct_colors))
    except Exception as e:
        # Log the error and return a meaningful error response
        # Or use logging instead of print
        logging.error(f"Unexpected error: {e}")
        return Response({'error': 'Internal server error'}, status=500)


@api_view(['GET'])
def getAllMaterials(request):
    distinct_materials = ProductTag.objects.filter(category='Material').values_list(
        'name', flat=True).distinct()
    return Response(list(distinct_materials))


@api_view(['GET'])
def getAllShapes(request):
    distinct_shapes = ProductTag.objects.filter(category='Shape').values_list(
        'name', flat=True).distinct()
    return Response(list(distinct_shapes))


@api_view(['GET'])
def getSearchProducts(request):
    search_term = request.GET.get('search', None)
    if search_term:
        products = ProductInfo.objects.filter(
            Q(productInstance__isnull=False) & Q(productInstance__online=True)).distinct()
        products = products.filter(
            Q(model_number__icontains=search_term) | Q(name__icontains=search_term)
        ).order_by('id').prefetch_related(*storefront_prefetches())[:6]
        serializer = ProductSerializer(products, many=True)
        return Response(serializer.data)
    else:
        return Response([])


@api_view(['GET'])
def getTryOnFrames(request):
    """Frames (and colours) that can be tried on: online, with a try-on image."""
    products = (
        ProductInfo.objects.filter(
            productInstance__online=True,
            productInstance__productImage__image_type='tryon',
        )
        .prefetch_related(
            'productInstance__color_img',
            'productInstance__productImage',
        )
        .distinct()
        .order_by('model_number')
    )
    data = [row for row in TryOnFrameSerializer(products, many=True).data
            if row['colors']]
    return Response(data)
