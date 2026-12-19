from django.shortcuts import get_object_or_404
from django.contrib.auth import authenticate, login, logout
from rest_framework.response import Response
from django.contrib.auth import get_user_model
from rest_framework.decorators import (
    api_view, permission_classes, authentication_classes, parser_classes, throttle_classes)
from rest_framework.throttling import UserRateThrottle
from rest_framework.permissions import IsAuthenticated
from General.models import Coupon, Address
from General.serializer import CustomerCouponSerializer, ImageSerializer, AddressSerializer
from rest_framework.parsers import MultiPartParser
from django.conf import settings
from django.db import IntegrityError, transaction
from Prescription.models import PrescriptionInfo
from Prescription.serializer import PrescriptionSerializer
from .serializer import *
from rest_framework import status
from Customer.account_guard import guard_expected_account
from rest_framework.authentication import SessionAuthentication
from Leoptique.throttles import RegisterThrottle, SkipOnAccountMismatch
from google.oauth2 import id_token
from django.utils import timezone
import uuid
import datetime
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from .models import CustomerInfo, ShoppingCart, StoreCreditActivity, WishList, PasswordResetCode
from oauth2_provider.models import AccessToken, Application, RefreshToken
from rest_framework.permissions import AllowAny
from google.auth.transport import requests as google_requests
import uuid
from django.core.cache import cache
from Order.serializer import OrderSerializer
from Order.models import OrderInfo
from Leoptique.client_ip import get_client_ip
# from django.contrib.auth.backends import ModelBackend

# Create your views here.

User = get_user_model()

# Backend used when logging a user in without authenticate() (sign-up,
# guest -> account). Several AUTHENTICATION_BACKENDS are configured, so
# login() refuses to guess and raises unless one is named.
MODEL_BACKEND = 'django.contrib.auth.backends.ModelBackend'


def _rate_limit_response():
    # A fresh Response per request: a shared module-level instance would carry
    # cookies that middleware set on it for one visitor over to the next.
    return Response(
        {'error': 'Too many attempts. Please try again later.'},
        status=status.HTTP_429_TOO_MANY_REQUESTS,
    )


def _is_rate_limited(key, max_attempts=5, window=300):
    """Return True if rate limit exceeded. window = seconds (default 5 min)."""
    count = cache.get(key, 0)
    if count >= max_attempts:
        return True
    cache.set(key, count + 1, window)
    return False


def _rate_limit_reached(key, max_attempts=5):
    return cache.get(key, 0) >= max_attempts


def _record_failure(key, window=300):
    cache.set(key, cache.get(key, 0) + 1, window)


def _s(value):
    """Stripped client string; '' for anything else (numbers/lists in a JSON
    body used to crash .strip() with an HTTP 500)."""
    return value.strip() if isinstance(value, str) else ''


def _normalize_email(value):
    return _s(value).lower()


def _find_user_by_email(email):
    """Case-insensitive lookup; accounts created before emails were
    normalised may have mixed-case usernames."""
    return User.objects.filter(username__iexact=email).order_by('id').first()


BLOCKED_ACCOUNT = {
    'error': 'This account is not able to sign in or place orders. Please contact support.',
    'code': 'account_blocked',
}


def _blocked_response():
    return Response(BLOCKED_ACCOUNT, status=status.HTTP_403_FORBIDDEN)


def revoke_oauth_tokens(user):
    """Delete every OAuth access / refresh token of `user` (logout, password
    reset). Tokens used to outlive both."""
    if user is None or not getattr(user, 'pk', None):
        return
    RefreshToken.objects.filter(user=user).delete()
    AccessToken.objects.filter(user=user).delete()


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def get_user(request):
    user = request.user
    serializer = CustomerSerializer(user)
    return Response(serializer.data)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def is_authenticated(request):
    return Response({'account': request.user.pk}, status=status.HTTP_200_OK)

# Below is shopping cart views


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def getShoppingCart(request, cart_id):
    if not request.user.shopping_cart_id or cart_id != request.user.shopping_cart_id:
        return Response({'error': 'Shopping cart not found'}, status=status.HTTP_404_NOT_FOUND)
    shopping_cart = ShoppingCart.objects.get(id=cart_id)
    serializer = ShoppingCartSerializer(shopping_cart)
    return Response(serializer.data)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@guard_expected_account
def getUserShoppingCart(request, cart_id):
    user = request.user
    shopping_cart = user.shopping_cart

    # Guard: if the FK was set to NULL (cart deleted), lazily create a new one
    if shopping_cart is None:
        shopping_cart = ShoppingCart.objects.create()
        CustomerInfo.objects.filter(pk=user.pk).update(shopping_cart=shopping_cart)

    # cart_id (URL param) is NOT trusted for merging — it's just a client-side
    # cache-consistency hint ("is this still my cart?"), not proof of
    # ownership of whatever cart that id happens to point to. The only cart
    # ever merged in is the one tied to *this request's own session* below.

    _merge_session_guest_cart(request, shopping_cart)

    serializer = ShoppingCartSerializer(shopping_cart)
    return Response(serializer.data)


def _merge_session_guest_cart(request, shopping_cart):
    """Move the items of this session's guest cart (if any) into the
    account's cart. Called by every endpoint that hands a signed-in customer
    their cart, so items added before signing in are never left behind."""
    guest_cart_id = request.session.get("guest_cart_id")
    if not guest_cart_id:
        return
    if guest_cart_id == shopping_cart.id:
        del request.session["guest_cart_id"]
        return
    # The merge and the session's release of the guest cart commit together:
    # a guest add that waited on the cart lock re-reads the stored session
    # once the lock is free, and finds the cart is no longer this session's
    # (guest_cart_closed) -- also for a cart kept because it still holds a
    # refused pair.
    from django.db import transaction
    with transaction.atomic():
        try:
            guest_cart = ShoppingCart.objects.get(id=guest_cart_id)
            shopping_cart.merge_with(
                guest_cart, pending_order_id=request.session.get("guest_pending_order_id"))
        except ShoppingCart.DoesNotExist:
            pass
        del request.session["guest_cart_id"]
        if request.session.session_key:
            request.session.save()


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@guard_expected_account
def createShoppingCart(request):
    if request.user.shopping_cart_id:
        # Already has one — behave like a fetch rather than minting a second,
        # orphaned cart the user's shopping_cart FK will never point to.
        cart = request.user.shopping_cart
        _merge_session_guest_cart(request, cart)
        serializer = ShoppingCartSerializer(cart)
        return Response(serializer.data, status=status.HTTP_200_OK)

    serializer = ShoppingCartSerializer(data=request.data, context={'request': request})
    if serializer.is_valid():
        cart = serializer.save()
        CustomerInfo.objects.filter(pk=request.user.pk).update(shopping_cart=cart)
        _merge_session_guest_cart(request, cart)
        return Response(ShoppingCartSerializer(cart).data, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


def _id_list(value):
    """[1, "2"] -> [1, 2]; missing -> []; anything that is not a list of ids -> None."""
    if value is None:
        return []
    if not isinstance(value, list):
        return None
    ids = []
    for item in value:
        if isinstance(item, bool):
            return None
        if isinstance(item, int):
            ids.append(item)
        elif isinstance(item, str) and item.isdigit():
            ids.append(int(item))
        else:
            return None
    return ids


@api_view(['PATCH'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@guard_expected_account
def updateShoppingCart(request, cart_id):
    if not request.user.shopping_cart_id or cart_id != request.user.shopping_cart_id:
        return Response({'error': 'Shopping cart not found'}, status=status.HTTP_404_NOT_FOUND)

    shopping_cart = ShoppingCart.objects.get(id=cart_id)

    # Incremental edits (current frontend): {"add_set_ids": [..]} and/or
    # {"remove_set_ids": [..]}. They touch only the ids named, so a stale tab,
    # a second tab or two overlapping adds can no longer wipe items the client
    # did not know about. The legacy whole-cart `eyeglasses_set` overwrite
    # below stays as it was for the bundle still in customers' browsers.
    if 'add_set_ids' in request.data or 'remove_set_ids' in request.data:
        add_ids = _id_list(request.data.get('add_set_ids'))
        remove_ids = _id_list(request.data.get('remove_set_ids'))
        if add_ids is None or remove_ids is None:
            return Response({'error': 'add_set_ids / remove_set_ids must be lists of ids'},
                            status=status.HTTP_400_BAD_REQUEST)
        from Order.ownership import owned_complete_sets
        from Order.models import CompleteSet
        with transaction.atomic():
            ShoppingCart.objects.select_for_update().get(pk=shopping_cart.pk)
            if add_ids:
                # Only items this caller owns that are not on an order, judged
                # after the rows are locked (two accounts holding one guest
                # token cannot both attach the same pair).
                from Order.ownership import attach_for_account
                wanted = list(owned_complete_sets(request).filter(
                    id__in=add_ids, order__isnull=True).values_list('id', flat=True))
                allowed = attach_for_account(
                    request.user, wanted, request=request, require_owned=True)
                to_add = list(CompleteSet.objects.filter(id__in=allowed).select_related('frame'))
                # #5: a frame that cannot be sold cannot be NEWLY added. Pairs
                # already in the cart are not re-checked (the cart shows a
                # notice), so removing something else never breaks.
                already = set(shopping_cart.eyeglasses_set.filter(
                    id__in=[c.id for c in to_add]).values_list('id', flat=True))
                from Product.availability import blocked_items, blocked_items_body
                blocked = blocked_items([c for c in to_add if c.id not in already])
                if blocked:
                    transaction.set_rollback(True)
                    return Response(blocked_items_body(blocked), status=status.HTTP_409_CONFLICT)
                shopping_cart.eyeglasses_set.add(*to_add)
            if remove_ids:
                shopping_cart.eyeglasses_set.remove(*remove_ids)
        return Response(ShoppingCartSerializer(shopping_cart).data, status=status.HTTP_200_OK)

    serializer = ShoppingCartSerializer(
        instance=shopping_cart, data=request.data, partial=True, context={'request': request})

    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)
    else:
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
def login_view(request):
    ip = get_client_ip(request)
    rl_key = f'rl:login:{ip}'
    # Only failed attempts count, so a customer who signs in and out a few
    # times (or several people behind one IP) is not locked out.
    if _rate_limit_reached(rl_key, max_attempts=10):
        return _rate_limit_response()

    username = _normalize_email(request.data.get('username'))
    password = request.data.get('password')
    password = password if isinstance(password, str) else ''
    existing = _find_user_by_email(username) if username else None
    user = authenticate(
        request,
        username=existing.username if existing else username,
        password=password,
    )
    if user is not None:
        if user.in_blacklist:
            # Right password, blocked account: say so (no enumeration issue,
            # the caller already proved they know the password).
            return _blocked_response()
        login(request, user)
        return Response({"message": "Login successful!", "account": user.pk})
    _record_failure(rl_key)
    return Response({"error": "Invalid credentials"}, status=400)


@api_view(['POST'])
@guard_expected_account(allow_anonymous=True)
def logout_view(request):
    user = request.user if request.user.is_authenticated else None
    logout(request)
    revoke_oauth_tokens(user)
    response = Response({"message": "Logged out successfully!"})
    # Tokens are revoked above; also expire the legacy OAuth cookies that
    # earlier Google sign-ins left in the browser.
    response.delete_cookie("access_token",  path="/", domain=settings.COOKIE_DOMAIN, samesite="None")
    response.delete_cookie("refresh_token", path="/", domain=settings.COOKIE_DOMAIN, samesite="None")
    return response


@api_view(["POST"])
@permission_classes([AllowAny])
def google_login(request):
    credential = request.data.get("credential")
    if not credential:
        return Response({"error": "Missing credential"}, status=400)

    if not settings.GOOGLE_OAUTH_CLIENT_ID:
        return Response({"error": "Server misconfigured: missing GOOGLE_OAUTH_CLIENT_ID"}, status=500)

    # verify against server-side Google client id (NOT request.data["clientId"])
    try:
        id_info = id_token.verify_oauth2_token(
            credential,
            google_requests.Request(),
            settings.GOOGLE_OAUTH_CLIENT_ID,
        )
        if id_info.get("iss") not in ["accounts.google.com", "https://accounts.google.com"]:
            return Response({"error": "Wrong issuer"}, status=400)
    except Exception:
        return Response({"error": "Invalid token"}, status=400)

    email = id_info.get("email")
    if not email:
        return Response({"error": "Missing email"}, status=400)

    if id_info.get("email_verified") is not True:
        return Response({"error": "Email not verified"}, status=400)

    family_name = id_info.get("family_name", "")
    given_name = id_info.get("given_name", "")
    picture = id_info.get("picture", "")

    # One account per address, however it is capitalised: sign-up, login and
    # password reset all match case-insensitively (_find_user_by_email), so
    # Google must too. A case-sensitive get_or_create made "Jane@x.com" a
    # second account next to "jane@x.com".
    user = _find_user_by_email(email)
    created = False
    if user is None:
        try:
            with transaction.atomic():
                user = CustomerInfo.objects.create(
                    username=_normalize_email(email), email=_normalize_email(email),
                    first_name=given_name, last_name=family_name, icon_url=picture)
            created = True
        except IntegrityError:
            # Two first-time Google sign-ins raced; use the account that won.
            user = _find_user_by_email(email)
            if user is None:
                raise
    if user.in_blacklist:
        return _blocked_response()
    if not created:
        user.first_name = given_name
        user.last_name = family_name
        user.icon_url = picture
        user.save(update_fields=['first_name', 'last_name', 'icon_url'])

    # Send welcome email for first-time Google users
    if created:
        try:
            from Customer.email_service import send_welcome_email
            send_welcome_email(user)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                'Failed to send welcome email to user %s', user.pk)

    # No OAuth access / refresh token is minted any more (audit P2-5): the
    # storefront signs in through the Django session only and nothing reads
    # the old access_token / refresh_token cookies. A cookie-borne token also
    # skipped CSRF checks and survived logout.
    user.backend = "django.contrib.auth.backends.ModelBackend"
    login(request, user)

    user_brief = {
        "first_name": user.first_name,
        "last_name": user.last_name,
        "email": email,
        "phone": user.phone,
        "gender": user.gender,
        "icon_url": user.icon_url,
        "account": user.pk,
    }
    response = Response(user_brief, status=200)

    return response


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def getCustomerProfile(request):
    user = request.user
    serializer = CustomerProfileSerializer(user)
    return Response(serializer.data)


@api_view(['PATCH'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@guard_expected_account
def updateCustomerProfile(request):
    user = request.user
    serializer = CustomerProfileSerializer(
        user, data=request.data, partial=True)
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data)
    return Response(serializer.errors, status=400)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([RegisterThrottle])
def createCustomer(request):
    from django.core.validators import validate_email

    data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
    email = _normalize_email(data.get('username'))
    password = data.get('password')
    password = password if isinstance(password, str) else ''
    try:
        validate_email(email)
    except ValidationError:
        return Response({'username': ['Please enter a valid email address.']}, status=400)
    if _find_user_by_email(email):
        return Response({'username': ['An account with this email already exists.']}, status=400)
    try:
        validate_password(password, user=CustomerInfo(username=email, email=email))
    except ValidationError as e:
        return Response({'password': e.messages}, status=400)
    data['username'] = email

    serializer = CustomerCreateSerializer(data=data)
    if serializer.is_valid():
        serializer.save()
        login(request, serializer.instance, backend=MODEL_BACKEND)
        try:
            from Customer.email_service import send_welcome_email
            send_welcome_email(serializer.instance)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                'Failed to send welcome email to user %s', serializer.instance.pk)
        return Response("User created successfully", status=201)
    return Response(serializer.errors, status=400)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def getCustomerOrders(request):
    user = request.user
    # Only orders the customer actually paid for. An UNPAID row is a checkout
    # attempt (created when the payment step opens, cancelled when they step
    # back); listing those made every abandoned attempt look like a
    # "Canceled" order the customer never placed. Staff still see them all.
    orders = OrderInfo.objects.filter(customer=user).exclude(payment_status='UNPAID')
    serializer = OrderSerializer(orders, many=True)
    return Response(serializer.data)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def getCustomerStoreCreditActivity(request):
    user = request.user
    activities = StoreCreditActivity.objects.filter(customer=user)
    serializer = StoreCreditActivitySerializer(activities, many=True)
    return Response(serializer.data)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def getCustomerPrescription(request):
    user = request.user
    prescription = PrescriptionInfo.objects.filter(
        customer=user, archived_at__isnull=True)
    serializer = PrescriptionSerializer(prescription, many=True)
    return Response(serializer.data)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def getCustomerCoupon(request):
    from django.db.models import Q
    from django.utils import timezone

    user = request.user
    # valid_customer empty means "valid for every customer" (same rule
    # Order/service/order_service.py's is_coupon_applicable uses) — a
    # plain `valid_customer=user` filter would only ever show coupons
    # this customer was individually added to and silently hide every
    # general/sitewide promo code, which is most of them.
    # Personal coupons (the newsletter welcome code, tied to one subscriber)
    # are never listed: with an empty valid_customer they would otherwise show
    # up in EVERY customer's list.
    from General.coupon_rules import site_today
    today = site_today()
    coupon = Coupon.objects.filter(online=True, newsletter_subscriber__isnull=True).filter(
        Q(valid_customer=user) | Q(valid_customer__isnull=True)
    ).filter(
        Q(expire_date__isnull=True) | Q(expire_date__gte=today)
    ).filter(
        Q(valid_from__isnull=True) | Q(valid_from__lte=today)
    ).distinct()
    serializer = CustomerCouponSerializer(coupon, many=True)
    return Response(serializer.data)


AVATAR_MAX_BYTES = 2 * 1024 * 1024          # raw upload
AVATAR_MAX_PIXELS = 24_000_000              # decompression-bomb guard (before decoding)
AVATAR_MAX_EDGE = 512                       # stored size


class AvatarUploadThrottle(SkipOnAccountMismatch, UserRateThrottle):
    scope = 'avatar_upload'
    rate = '20/hour'


def _reencode_avatar(upload):
    """Validate an uploaded picture with Pillow and return (ContentFile, ext).
    The stored file is a fresh, EXIF-stripped, downscaled re-encode, never the
    client's bytes. Raises ValueError with a user-safe message."""
    from io import BytesIO
    from django.core.files.base import ContentFile
    from PIL import Image, ImageOps, UnidentifiedImageError

    if upload.size > AVATAR_MAX_BYTES:
        raise ValueError('Image is too large (2 MB max).')
    try:
        probe = Image.open(upload)
        if probe.format not in ('JPEG', 'PNG', 'WEBP', 'GIF'):
            raise ValueError('Please upload a JPEG, PNG, WebP or GIF image.')
        width, height = probe.size
        if width * height > AVATAR_MAX_PIXELS:
            raise ValueError('Image dimensions are too large.')
        probe.verify()                      # structural check; the file must be reopened
        upload.seek(0)
        image = Image.open(upload)
        image = ImageOps.exif_transpose(image)
        image.thumbnail((AVATAR_MAX_EDGE, AVATAR_MAX_EDGE))
        has_alpha = image.mode in ('RGBA', 'LA', 'P') and 'transparency' in image.info \
            or image.mode in ('RGBA', 'LA')
        out = BytesIO()
        if has_alpha:
            image.convert('RGBA').save(out, format='PNG', optimize=True)
            ext = 'png'
        else:
            image.convert('RGB').save(out, format='JPEG', quality=88, optimize=True)
            ext = 'jpg'
    except ValueError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError):
        raise ValueError('That file is not a valid image.')
    return ContentFile(out.getvalue()), ext


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser])
@throttle_classes([AvatarUploadThrottle])
@guard_expected_account
def uploadCustomerAvatar(request):
    """Signed-in customers only. The client's `title` and file name are ignored;
    the picture is validated, downscaled and re-encoded, then served from
    MEDIA like before (response shape unchanged: {image_url})."""
    upload = request.FILES.get('image')
    if upload is None:
        return Response({'image': ['No image was submitted.']}, status=400)
    try:
        content, ext = _reencode_avatar(upload)
    except ValueError as exc:
        return Response({'image': [str(exc)]}, status=400)
    from General.models import ImageUpload
    record = ImageUpload(title=('avatar user %s' % request.user.pk)[:150])
    record.image.save('u%s-%s.%s' % (request.user.pk, uuid.uuid4().hex, ext), content, save=False)
    record.save()
    image_url = request.build_absolute_uri(record.image.url)
    return Response({'image_url': image_url}, status=201)


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@guard_expected_account
def addCustomerPrescription(request):
    user = request.user
    serializer = PrescriptionSerializer(data=request.data)
    if serializer.is_valid():
        from Prescription.limits import create_with_cap
        return create_with_cap(request, serializer, customer=user)
    return Response(serializer.errors, status=400)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def getCustomerAddress(request):
    user = request.user
    address = Address.objects.filter(customer=user)
    serializer = AddressSerializer(address, many=True)
    return Response(serializer.data)


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@guard_expected_account
def addCustomerAddress(request):
    user = request.user
    serializer = AddressSerializer(data=request.data)
    if serializer.is_valid():
        serializer.save(customer=user)
        return Response(serializer.data, status=201)
    return Response(serializer.errors, status=400)


@api_view(['PATCH'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@guard_expected_account
def updateCustomerAddress(request, address_id):
    try:
        address = Address.objects.get(id=address_id, customer=request.user)
    except Address.DoesNotExist:
        return Response({'error': 'Address not found'}, status=status.HTTP_404_NOT_FOUND)

    serializer = AddressSerializer(
        instance=address, data=request.data, partial=True)
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data, status=200)
    return Response(serializer.errors, status=400)


@api_view(['DELETE'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@guard_expected_account
def deleteCustomerAddress(request, address_id):
    try:
        address = Address.objects.get(id=address_id, customer=request.user)
    except Address.DoesNotExist:
        return Response({'error': 'Address not found'}, status=status.HTTP_404_NOT_FOUND)

    address.delete()
    return Response(status=204)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@guard_expected_account
def getUserWishList(request):
    user = request.user
    wish_list = user.wish_list

    # Guard: if the FK was set to NULL (wish list deleted), lazily create a new one
    if wish_list is None:
        wish_list = WishList.objects.create()
        CustomerInfo.objects.filter(pk=user.pk).update(wish_list=wish_list)

    serializer = WishListSerializer(wish_list)
    return Response(serializer.data)


# Security fix 2026-11-11: these took any wish-list id with no check at all
# (sequential ids; read, replace, delete). Now only the signed-in owner's
# list, the list this signed-out session created, or staff; else 404.

def _wish_list_not_found():
    return Response({'error': 'WishList not found'}, status=status.HTTP_404_NOT_FOUND)


def _owned_wish_list(request, list_id):
    from Order.ownership import caller_owns_wish_list
    if not caller_owns_wish_list(request, list_id):
        return None
    return WishList.objects.filter(id=list_id).first()


@api_view(['GET'])
def getTargetWishList(request, list_id):
    wish_list = _owned_wish_list(request, list_id)
    if wish_list is None:
        return _wish_list_not_found()

    serializer = WishListSerializer(wish_list)
    return Response(serializer.data)


@api_view(['POST'])
@guard_expected_account
def addWishList(request):
    from Order.ownership import SESSION_WISH_LIST_KEY
    if request.user.is_authenticated and request.user.wish_list_id:
        # Already has one: hand it back rather than minting an orphan.
        return Response(WishListSerializer(request.user.wish_list).data, status=200)
    serializer = WishListSerializer(data=request.data)
    if serializer.is_valid():
        wish_list = serializer.save()
        if request.user.is_authenticated:
            CustomerInfo.objects.filter(pk=request.user.pk).update(wish_list=wish_list)
        else:
            request.session[SESSION_WISH_LIST_KEY] = wish_list.pk
        return Response(serializer.data, status=201)
    return Response(serializer.errors, status=400)


@api_view(['PATCH'])
@guard_expected_account
def updateWishList(request, list_id):
    wish_list = _owned_wish_list(request, list_id)
    if wish_list is None:
        return _wish_list_not_found()

    # Incremental edits (current frontend): {"add_product_ids": [..]} and/or
    # {"remove_product_ids": [..]} touch only the products named, inside one
    # transaction on the locked list, so two tabs / two quick taps can no
    # longer overwrite each other (audit B4 / Codex W02). Both are idempotent.
    # The whole-list `product` PATCH below stays for the bundle still in
    # customers' browsers; when both are sent the ids win.
    if 'add_product_ids' in request.data or 'remove_product_ids' in request.data:
        add_ids = _id_list(request.data.get('add_product_ids'))
        remove_ids = _id_list(request.data.get('remove_product_ids'))
        if add_ids is None or remove_ids is None:
            return Response({'error': 'add_product_ids / remove_product_ids must be lists of ids'},
                            status=status.HTTP_400_BAD_REQUEST)
        from Product.models import ProductInfo
        with transaction.atomic():
            locked = WishList.objects.select_for_update().get(pk=wish_list.pk)
            if add_ids:
                # Every id must exist, and the product added is the CURRENT
                # record of its model (model_number is not unique after a
                # re-import: the old record is offline), the same resolution
                # the whole-list PATCH uses. An unknown id fails the whole
                # request instead of being silently skipped (fix-review #3).
                found = {p.id: p for p in ProductInfo.objects.filter(id__in=add_ids)}
                missing = sorted(set(add_ids) - set(found))
                if missing:
                    return Response(
                        {'error': 'Some products are no longer available.', 'missing': missing},
                        status=status.HTTP_400_BAD_REQUEST)
                resolved = []
                for pid in add_ids:
                    current = ProductInfo.objects.current(found[pid].model_number)
                    resolved.append(current or found[pid])
                locked.product.add(*resolved)
            if remove_ids:
                # Remove the whole model, whichever record of it is on the
                # list (an older record may have been saved before a re-import).
                models = list(ProductInfo.objects.filter(id__in=remove_ids)
                              .values_list('model_number', flat=True))
                locked.product.remove(*locked.product.filter(model_number__in=models))
                locked.product.remove(*remove_ids)
            locked.save(update_fields=['updated_at'])
        return Response(WishListSerializer(locked).data, status=200)

    serializer = WishListSerializer(
        instance=wish_list, data=request.data, partial=True)
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data, status=200)
    return Response(serializer.errors, status=400)


@api_view(['DELETE'])
@guard_expected_account
def deleteWishList(request, list_id):
    wish_list = _owned_wish_list(request, list_id)
    if wish_list is None:
        return _wish_list_not_found()

    wish_list.delete()
    return Response(status=204)


User = get_user_model()


@api_view(['POST'])
@permission_classes([AllowAny])
def request_password_reset_code(request):
    email = _normalize_email(request.data.get('email'))
    if not email:
        return Response(
            {'error': 'Email is required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    generic_msg = 'If an account with that email exists, a verification code has been sent.'

    if not PasswordResetCode.can_request(email):
        return Response({'message': generic_msg}, status=status.HTTP_200_OK)

    user = _find_user_by_email(email)
    if user is None:
        return Response({'message': generic_msg}, status=status.HTTP_200_OK)

    code = PasswordResetCode.generate_code()
    reset_obj = PasswordResetCode(email=email)
    reset_obj.set_code(code)
    reset_obj.save()

    try:
        from Customer.email_service import send_password_reset_code
        send_password_reset_code(email, code, user.first_name)
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            'Failed to send password reset code to user %s', user.pk)

    return Response({'message': generic_msg}, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
def verify_password_reset_code(request):
    email = _normalize_email(request.data.get('email'))
    code = _s(request.data.get('code'))

    if email and _is_rate_limited(f'rl:verify:{email}'):
        return _rate_limit_response()

    if not email or not code:
        return Response(
            {'error': 'Email and code are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        reset_code = PasswordResetCode.objects.filter(
            email=email, used=False
        ).latest('created_at')
    except PasswordResetCode.DoesNotExist:
        return Response(
            {'error': 'Invalid or expired code.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not reset_code.is_valid:
        return Response(
            {'error': 'Invalid or expired code.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    reset_code.attempts += 1
    reset_code.save(update_fields=['attempts'])

    if not reset_code.check_code(code):
        return Response(
            {'error': 'Invalid or expired code.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return Response({'message': 'Code verified.'}, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
def reset_password(request):
    email = _normalize_email(request.data.get('email'))
    code = _s(request.data.get('code'))
    new_password = _s(request.data.get('new_password')) and request.data.get('new_password')
    confirm_password = _s(request.data.get('confirm_password')) and request.data.get('confirm_password')

    if email and _is_rate_limited(f'rl:reset:{email}'):
        return _rate_limit_response()

    if not all([email, code, new_password, confirm_password]):
        return Response(
            {'error': 'All fields are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if new_password != confirm_password:
        return Response(
            {'error': 'Passwords do not match.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        reset_code = PasswordResetCode.objects.filter(
            email=email, used=False
        ).latest('created_at')
    except PasswordResetCode.DoesNotExist:
        return Response(
            {'error': 'Invalid or expired code.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not reset_code.is_valid:
        return Response(
            {'error': 'Invalid or expired code.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    reset_code.attempts += 1
    reset_code.save(update_fields=['attempts'])

    if not reset_code.check_code(code):
        return Response(
            {'error': 'Invalid or expired code.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    user = _find_user_by_email(email)
    if user is None:
        return Response(
            {'error': 'Invalid or expired code.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        validate_password(new_password, user=user)
    except ValidationError as e:
        return Response(
            {'error': e.messages},
            status=status.HTTP_400_BAD_REQUEST,
        )

    user.set_password(new_password)
    user.save()
    # set_password already invalidates the user's other login sessions (the
    # session hash is derived from the password); OAuth tokens are separate.
    revoke_oauth_tokens(user)

    reset_code.used = True
    reset_code.save(update_fields=['used'])
    PasswordResetCode.objects.filter(email=email, used=False).update(used=True)

    return Response(
        {'message': 'Password reset successfully.'},
        status=status.HTTP_200_OK,
    )


# ── Guest → Account creation (post-purchase) ─────────────────────────────────

def _copy_address_to_book(snapshot, user):
    """Save the guest's checkout address in ``user``'s address book as a NEW
    row (never the order's own row), unless the account already has an
    identical one."""
    from General.models import Address
    fields = ('full_name', 'phone', 'address', 'city', 'province_state', 'country', 'post_code')

    def norm(addr):
        return tuple(str(getattr(addr, f) or '').strip() for f in fields)
    wanted = norm(snapshot)
    for existing in Address.objects.filter(customer=user):
        if norm(existing) == wanted:
            return existing
    return Address.objects.create(
        customer=user, instruction=snapshot.instruction,
        **{f: getattr(snapshot, f) for f in fields})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([RegisterThrottle])
def createFromGuest(request):
    """
    Create an account from a guest checkout and link the guest order.

    POST body:
        email        – str (must match the guest order)
        password     – str
        order_number – str
    """
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError

    email        = _normalize_email(request.data.get('email'))
    password     = request.data.get('password')
    password     = password if isinstance(password, str) else ''
    order_number = _s(request.data.get('order_number'))

    if not email or not password:
        return Response({'error': 'Email and password are required'},
                        status=status.HTTP_400_BAD_REQUEST)

    # Check if account already exists
    if _find_user_by_email(email):
        return Response({'error': 'An account with this email already exists'},
                        status=status.HTTP_409_CONFLICT)

    # Validate password strength
    try:
        validate_password(password)
    except ValidationError as e:
        return Response({'error': e.messages}, status=status.HTTP_400_BAD_REQUEST)

    # Create the user
    user = CustomerInfo.objects.create_user(username=email, email=email, password=password)

    # Link guest order(s) to the new account. The order's own address is a
    # frozen snapshot and stays UNOWNED forever; the customer gets a SEPARATE
    # address-book copy (deduplicated), so editing/deleting it later cannot
    # change what the order ships to.
    if order_number:
        from django.db import transaction
        from Order.models import OrderInfo
        from General.models import Address
        from Product.models import ProductReview
        with transaction.atomic():
            guest_orders = (OrderInfo.objects.select_for_update().filter(
                order_number=order_number, email__iexact=email, customer=None))
            for order in guest_orders:
                order.customer = user
                order.save(update_fields=['customer'])
                snapshot = order.address
                if snapshot is not None and snapshot.customer_id is None:
                    _copy_address_to_book(snapshot, user)
                # Reviews written through this order's invitation link become
                # the new account's (shown in My Reviews).
                ProductReview.objects.filter(
                    order=order, customer=None, verified_buyer=True).update(customer=user)

    # Auto-login
    login(request, user, backend=MODEL_BACKEND)

    # Send welcome email
    try:
        from Customer.email_service import send_welcome_email
        send_welcome_email(user)
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            'Failed to send welcome email to user %s', user.pk)

    return Response({'success': True, 'message': 'Account created successfully'},
                    status=status.HTTP_201_CREATED)
