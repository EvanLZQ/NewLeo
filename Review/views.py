"""Review API (mounted at /api/reviews/).

  GET  product/<model>              public: approved reviews + summary
  GET  eligibility/<model>          may the signed-in shopper review it? (+ their review)
  POST product/<model>              signed-in verified buyer: create / edit own review
  GET  mine                         signed-in: own reviews (status, rejection reason) + "waiting for your review"
  GET  invite/<token>               invitation link: the order's items and any reviews already written
  POST invite/<token>               invitation link: create / edit the review of one item
  POST unsubscribe                  {token}: stop review invitations for that email
"""
from django.core.cache import cache
from django.db.models import Avg, Count, Prefetch
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from Customer.account_guard import check_expected_account
from Leoptique.client_ip import get_client_ip
from Product.models import ProductInfo, ProductInstance, ProductReview

from . import eligibility as elig
from .invites import email_from_optout_token, invite_for_token, items_to_review
from .models import ReviewInvite, ReviewInviteOptOut
from .serializers import PublicReviewSerializer, ReviewInputSerializer, own_review_data, product_card
from .services import ReviewConflict, save_review

# Submissions (create or edit) per hour.
USER_LIMIT, IP_LIMIT, INVITE_LIMIT = 10, 30, 10
WINDOW = 3600


def _hit(key, limit):
    """Count one attempt; True when the limit was already reached."""
    count = cache.get(key, 0)
    if count >= limit:
        return True
    cache.set(key, count + 1, WINDOW)
    return False


def _throttled(request, owner_key, owner_limit):
    ip = get_client_ip(request)
    # Evaluate both so each bucket counts the attempt.
    a = _hit(f'rl:review:ip:{ip}', IP_LIMIT)
    b = _hit(f'rl:review:{owner_key}', owner_limit)
    return a or b


def _too_many():
    return Response({'error': 'You have sent a lot of reviews in a short time. Please try again later.'},
                    status=status.HTTP_429_TOO_MANY_REQUESTS)


def _errors(serializer):
    return Response({'error': 'Please check your review.', 'fields': {
        k: [str(m) for m in v] for k, v in serializer.errors.items()}}, status=status.HTTP_400_BAD_REQUEST)


def _current_or_404(qs, model):
    """The product the storefront shows for `model` (model_number is not
    unique, see ProductInfo.objects.current)."""
    product = qs.current(model)
    if product is None:
        raise Http404('Product not found')
    return product


def _product_qs():
    return ProductInfo.objects.prefetch_related(
        Prefetch('productInstance', queryset=ProductInstance.objects.prefetch_related('productImage')))


def _approved(product):
    return (ProductReview.objects.filter(product=product, status=ProductReview.STATUS_APPROVED)
            .select_related('order_item__frame').order_by('-created_at'))


def _product_reviews_response(model):
    product = _current_or_404(ProductInfo.objects, model)
    qs = _approved(product)
    agg = qs.aggregate(avg=Avg('rating'), count=Count('id'))
    dist = {str(i): 0 for i in range(1, 6)}
    for row in qs.order_by().values('rating').annotate(n=Count('id')):
        dist[str(row['rating'])] = row['n']
    return Response({
        'average': round(agg['avg'] or 0, 2),
        'count': agg['count'],
        'distribution': dist,
        'reviews': PublicReviewSerializer(qs[:100], many=True).data,
    })


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def product_review(request, model):
    if request.method == 'GET':
        return _product_reviews_response(model)
    if not request.user.is_authenticated:
        return Response({'error': 'Please sign in to write a review.', 'reason': elig.REASON_LOGIN_REQUIRED},
                        status=status.HTTP_401_UNAUTHORIZED)
    # P1-5: the page's account is not the session's any more (another tab switched): write nothing.
    refused = check_expected_account(request)
    if refused is not None:
        return refused
    product = _current_or_404(ProductInfo.objects, model)
    result = elig.check_account(request.user, product)
    if not result.eligible:
        return Response({'error': 'Only verified buyers can review this frame.', 'reason': result.reason},
                        status=status.HTTP_403_FORBIDDEN)
    if _throttled(request, f'user:{request.user.pk}', USER_LIMIT):
        return _too_many()
    serializer = ReviewInputSerializer(data=request.data)
    if not serializer.is_valid():
        return _errors(serializer)
    item = result.order_item
    try:
        review, created, changed = save_review(
            product, customer=request.user, email=request.user.username,
            order=item.order if item else None, order_item=item, data=serializer.validated_data)
    except ReviewConflict:
        return Response({'error': 'You have already reviewed this frame. Refresh to edit it.'},
                        status=status.HTTP_409_CONFLICT)
    return Response({'review': own_review_data(review), 'created': created, 'changed': changed},
                    status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([AllowAny])
def eligibility(request, model):
    product = _current_or_404(_product_qs(), model)
    result = elig.check_account(request.user, product)
    instance = result.order_item.frame if result.order_item is not None else None
    return Response({
        'authenticated': bool(request.user and request.user.is_authenticated),
        'eligible': result.eligible,
        'reason': result.reason,
        'product': product_card(product, instance),
        'review': own_review_data(result.review) if result.review is not None else None,
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def my_reviews(request):
    reviews = (ProductReview.objects.filter(customer=request.user)
               .select_related('product', 'order_item__frame')
               .prefetch_related('product__productInstance__productImage', 'order_item__frame__productImage')
               .order_by('-submitted_at', '-created_at'))
    reviewed = {r.product_id for r in reviews if r.verified_buyer}
    awaiting, seen = [], set()
    items = (elig.account_delivered_items(request.user)
             .prefetch_related('frame__productImage', 'frame__product__productInstance__productImage'))
    for item in items:
        pid = item.frame.product_id
        if pid in reviewed or pid in seen:
            continue
        seen.add(pid)
        awaiting.append({
            'order_item_id': item.id,
            'order_number': item.order.order_number,
            'ordered_at': item.order.created_at,
            'product': product_card(item.frame.product, item.frame),
        })
    return Response({'reviews': [own_review_data(r) for r in reviews], 'awaiting': awaiting})


def _invite_payload(invite):
    order = invite.order
    customer, email = elig.review_owner_for_order(order)
    rows, seen = [], set()
    items = elig.order_delivered_items(order).prefetch_related(
        'frame__productImage', 'frame__product__productInstance__productImage')
    for item in items:
        product = item.frame.product
        if product.id in seen:
            continue
        seen.add(product.id)
        review = elig.existing_review(product, customer=customer, email=email)
        rows.append({
            'order_item_id': item.id,
            'product': product_card(product, item.frame),
            'review': own_review_data(review) if review is not None else None,
        })
    return {'order_number': order.order_number, 'items': rows}


_INVALID_LINK = {'error': 'This review link is invalid or has expired.', 'reason': 'invalid_link'}


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def invite(request, token):
    inv = invite_for_token(token)
    if inv is None:
        return Response(_INVALID_LINK, status=status.HTTP_404_NOT_FOUND)
    if request.method == 'GET':
        return Response(_invite_payload(inv))

    try:
        item_id = int(request.data.get('order_item'))
    except (TypeError, ValueError):
        return Response({'error': 'Choose the frame you are reviewing.'}, status=status.HTTP_400_BAD_REQUEST)
    item = elig.order_delivered_items(inv.order).filter(pk=item_id).first()
    if item is None:  # not an item of THIS order
        return Response({'error': 'That frame is not part of this order.'}, status=status.HTTP_404_NOT_FOUND)
    if _throttled(request, f'invite:{inv.pk}', INVITE_LIMIT):
        return _too_many()
    serializer = ReviewInputSerializer(data=request.data)
    if not serializer.is_valid():
        return _errors(serializer)
    customer, email = elig.review_owner_for_order(inv.order)
    try:
        review, created, changed = save_review(item.frame.product, customer=customer, email=email,
                                               order=inv.order, order_item=item, data=serializer.validated_data)
    except ReviewConflict:
        return Response({'error': 'This frame was already reviewed. Refresh to edit it.'},
                        status=status.HTTP_409_CONFLICT)
    if inv.used_at is None:
        ReviewInvite.objects.filter(pk=inv.pk, used_at__isnull=True).update(used_at=timezone.now())
    return Response({'review': own_review_data(review), 'created': created, 'changed': changed,
                     'remaining': len(items_to_review(inv.order))},
                    status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
def unsubscribe(request):
    email = email_from_optout_token(str(request.data.get('token') or ''))
    if not email:
        return Response({'error': 'This unsubscribe link is invalid.'}, status=status.HTTP_400_BAD_REQUEST)
    ReviewInviteOptOut.objects.get_or_create(email=email)
    return Response({'ok': True})
