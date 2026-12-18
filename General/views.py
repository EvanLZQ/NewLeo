from rest_framework.response import Response
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from Leoptique.throttles import SubscribeThrottle
from rest_framework.permissions import AllowAny
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from .models import CurrencyConversion, FAQ, PageImage, NewsletterSubscriber, ContentCard
from .serializer import CurrencySerializer, FAQSerializer, PageImageSerializer, ContentCardSerializer
from django.conf import settings
from django.http import HttpResponse
from django.utils.xmlutils import SimplerXMLGenerator
from io import StringIO

# Create your views here.


@api_view(['GET'])
def getCurrencyConversion(request):
    currency = CurrencyConversion.objects.all()
    serializer = CurrencySerializer(currency, many=True)
    return Response(serializer.data)


@api_view(['GET'])
def getFAQContents(request):
    faq = FAQ.objects.all()
    serializer = FAQSerializer(faq, many=True)
    return Response(serializer.data)


@api_view(['GET'])
def getPageImage(request):
    imgPage = request.query_params.get('page')
    imgSection = request.query_params.get('section')
    pageImages = PageImage.objects.filter(
        page=imgPage, section=imgSection)
    serializer = PageImageSerializer(pageImages, many=True)
    return Response(serializer.data)


SUBSCRIBE_EMAIL_LIMIT = 5            # requests per normalised email ...
SUBSCRIBE_EMAIL_WINDOW = 24 * 3600   # ... per day (on top of the per-IP limit)


def _subscribe_email_limited(email):
    """True once this address was submitted too often (stops the form being
    used to hammer one inbox / probe one address). Shared DB cache, so it
    holds across gunicorn workers."""
    import hashlib
    from django.core.cache import cache
    key = 'subscribe-email:' + hashlib.sha256(email.encode()).hexdigest()
    cache.add(key, 0, SUBSCRIBE_EMAIL_WINDOW)
    try:
        return cache.incr(key) > SUBSCRIBE_EMAIL_LIMIT
    except ValueError:  # expired between add() and incr()
        cache.set(key, 1, SUBSCRIBE_EMAIL_WINDOW)
        return False


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([SubscribeThrottle])
def subscribe_newsletter(request):
    """
    Subscribe an email address; a NEW subscriber also gets a one-time welcome
    coupon (rules from WelcomeCouponSettings, editable in the admin).

    200 {status: 'subscribed', message, coupon: {...} | null}   new subscriber
    200 {status: 'already_subscribed', message}                 known address
        (never carries a code and never re-sends one)
    400 {error}  bad email         429  throttled
    The whole subscription is one transaction: if the coupon cannot be
    created nothing is stored and the visitor can simply try again.
    """
    from django.db import transaction
    from . import welcome_coupon
    from .models import WelcomeCouponSettings

    raw_email = request.data.get('email', '')
    if not isinstance(raw_email, str):
        return Response({'error': 'Please enter a valid email address.'}, status=400)
    email = raw_email.strip().lower()

    if not email:
        return Response({'error': 'Email is required.'}, status=400)
    if len(email) > 254:
        return Response({'error': 'Please enter a valid email address.'}, status=400)

    try:
        validate_email(email)
    except ValidationError:
        return Response({'error': 'Please enter a valid email address.'}, status=400)

    if _subscribe_email_limited(email):
        return Response({'detail': 'Request was throttled.'}, status=429)

    cfg = WelcomeCouponSettings.load()
    coupon = None
    with transaction.atomic():
        subscriber, created = NewsletterSubscriber.objects.get_or_create(
            email=email, defaults={'is_active': True})
        if created:
            if cfg.is_enabled:
                coupon = welcome_coupon.issue_welcome_coupon(subscriber, cfg)
                if cfg.send_email:
                    transaction.on_commit(
                        lambda sid=subscriber.pk, cid=coupon.pk:
                        welcome_coupon.send_coupon_email_after_commit(sid, cid))
            else:
                transaction.on_commit(lambda: _send_plain_confirmation(email))
        elif not subscriber.is_active:
            # A previously unsubscribed address coming back: re-activate it,
            # but it is not a new subscriber, so no (second) coupon.
            subscriber.is_active = True
            subscriber.save(update_fields=['is_active'])

    if not created:
        return Response({
            'status': 'already_subscribed',
            'message': "You're already subscribed. Your welcome offer was sent "
                       "when you first signed up.",
        }, status=200)
    return Response({
        'status': 'subscribed',
        'message': 'Thank you for subscribing!',
        'coupon': welcome_coupon.coupon_payload(coupon, cfg) if coupon else None,
    }, status=200)


def _send_plain_confirmation(email):
    """Welcome-offer switched off: keep the old plain confirmation email."""
    try:
        from Customer.email_service import send_newsletter_confirmation
        send_newsletter_confirmation(email)
    except Exception:
        import logging
        logging.getLogger(__name__).exception('Failed to send newsletter confirmation')


@api_view(['GET'])
@permission_classes([AllowAny])
def welcome_offer(request):
    """Public description of the subscribe-popup offer, so the frontend never
    hard-codes "50% off". No per-subscriber data."""
    from .models import WelcomeCouponSettings
    cfg = WelcomeCouponSettings.load()
    return Response({
        'enabled': cfg.is_enabled,
        'discount_percent': float(cfg.discount_percent),
        'valid_days': cfg.validity_days,
        'min_order_amount': (str(cfg.min_order_amount)
                             if cfg.min_order_amount is not None else None),
        'max_discount_amount': (str(cfg.max_discount_amount)
                                if cfg.max_discount_amount is not None else None),
        'scope': cfg.scope,
    })


@api_view(['GET'])
@permission_classes([AllowAny])
def get_content_cards(request):
    from django.utils import timezone
    from django.db.models import Q

    placement = request.query_params.get('placement')
    now = timezone.now()

    cards = ContentCard.objects.filter(is_active=True)
    if placement:
        cards = cards.filter(placement=placement)

    cards = cards.filter(
        Q(start_at__isnull=True) | Q(start_at__lte=now)
    ).filter(
        Q(end_at__isnull=True) | Q(end_at__gte=now)
    ).order_by('sort_order', 'id')

    serializer = ContentCardSerializer(cards, many=True)
    return Response(serializer.data)


# Public pages worth indexing. Account, cart, checkout, order tracking and the
# lens flow are deliberately absent (private or per-visitor state).
SITEMAP_STATIC_PATHS = [
    ('/', 'daily', '1.0'),
    ('/products', 'daily', '0.9'),
    ('/blogs', 'weekly', '0.6'),
    ('/faq', 'monthly', '0.5'),
    ('/why_choose_us', 'monthly', '0.4'),
    ('/our_story', 'monthly', '0.4'),
    ('/contact', 'monthly', '0.4'),
    ('/ourLens', 'monthly', '0.4'),
    ('/prescription_guide', 'monthly', '0.5'),
    ('/terms', 'yearly', '0.3'),
    ('/privacy', 'yearly', '0.3'),
    ('/return-policy', 'yearly', '0.3'),
    ('/shipping-policy', 'yearly', '0.3'),
    ('/intellectual-property', 'yearly', '0.3'),
    ('/pd-measure', 'monthly', '0.5'),
    ('/face-shape-quiz', 'monthly', '0.7'),
    ('/face-shape/oval', 'monthly', '0.7'),
    ('/face-shape/round', 'monthly', '0.7'),
    ('/face-shape/square', 'monthly', '0.7'),
    ('/face-shape/heart', 'monthly', '0.7'),
    ('/face-shape/diamond', 'monthly', '0.7'),
    ('/face-shape/oblong', 'monthly', '0.7'),
]


def sitemap_xml(request):
    """
    /api/general/sitemap.xml — home, listing and static pages, every online
    frame's detail page, and every blog post. Built from the live database on
    each request (a few hundred rows at most); crawlers hit it rarely.
    """
    from Product.models import ProductInfo
    from Blog.models import BlogInfo

    base = getattr(settings, 'SITE_BASE_URL', 'https://www.eyelovewear.com').rstrip('/')

    entries = [(path, None, freq, prio) for path, freq, prio in SITEMAP_STATIC_PATHS]

    # Same URL the product cards link to: /products/<model>/<first sku>
    products = (
        ProductInfo.objects
        .filter(productInstance__online=True)
        .distinct()
        .prefetch_related('productInstance')
    )
    for product in products:
        instance = next(
            (i for i in product.productInstance.all() if i.online), None)
        if instance is None:
            continue
        entries.append((f'/products/{product.model_number}/{instance.sku}',
                        None, 'weekly', '0.8'))

    for blog in BlogInfo.objects.filter(is_published=True).exclude(slug__isnull=True).exclude(slug=''):
        lastmod = (blog.published_at or blog.updated_at).date().isoformat()
        entries.append((f'/blogs/{blog.slug}', lastmod, 'monthly', '0.5'))

    out = StringIO()
    xml = SimplerXMLGenerator(out, 'utf-8')
    xml.startDocument()
    xml.startElement('urlset',
                     {'xmlns': 'http://www.sitemaps.org/schemas/sitemap/0.9'})
    for path, lastmod, freq, prio in entries:
        xml.startElement('url', {})
        for tag, value in (('loc', base + path), ('lastmod', lastmod),
                           ('changefreq', freq), ('priority', prio)):
            if value:
                xml.addQuickElement(tag, value)
        xml.endElement('url')
    xml.endElement('urlset')
    xml.endDocument()
    return HttpResponse(out.getvalue(), content_type='application/xml')


CONTACT_MAX_PER_HOUR = 5


def _text(value):
    """Client-supplied string, or '' for anything that is not one (a number or
    list in a JSON body used to blow up .strip() with an HTTP 500)."""
    return value.strip() if isinstance(value, str) else ''


@api_view(['POST'])
@permission_classes([AllowAny])
def contact_us(request):
    """
    Storefront "Contact us" form. Saves the message as a CustomerMessage
    (Django admin > Customer Messages), linked to the account when the
    visitor is signed in. If CONTACT_NOTIFY_EMAIL is configured, staff also
    get an email copy.
    """
    from django.core.cache import cache
    from Customer.models import CustomerMessage
    from Leoptique.client_ip import get_client_ip
    from Customer.account_guard import check_expected_account

    # P1-5: refuse before the rate-limit counter and the write when another tab switched the account.
    refused = check_expected_account(request)
    if refused is not None:
        return refused

    name = _text(request.data.get('name'))[:100]
    email = _text(request.data.get('email')).lower()
    order_number = _text(request.data.get('order_number'))[:40]
    message = _text(request.data.get('message'))

    if not email or not message:
        return Response({'error': 'Email and message are required.'}, status=400)
    try:
        validate_email(email)
    except ValidationError:
        return Response({'error': 'Please enter a valid email address.'}, status=400)
    if len(message) > 5000:
        return Response({'error': 'Message is too long (5000 characters max).'}, status=400)

    rl_key = f'rl:contact:{get_client_ip(request)}'
    sent = cache.get(rl_key, 0)
    if sent >= CONTACT_MAX_PER_HOUR:
        return Response({'error': 'Too many messages. Please try again later.'}, status=429)
    cache.set(rl_key, sent + 1, 3600)

    user = request.user if request.user and request.user.is_authenticated else None
    subject = f'Contact form: {order_number or name or email}'[:100]
    content = (
        f'From: {name or "(no name)"} <{email}>\n'
        f'Order number: {order_number or "-"}\n'
        f'Signed in as: {user.username if user else "guest"}\n\n'
        f'{message}'
    )
    CustomerMessage.objects.create(
        customer=user, subject=subject, content=content, message_from='Customer')

    notify = getattr(settings, 'CONTACT_NOTIFY_EMAIL', '')
    if notify:
        try:
            from django.core.mail import EmailMessage
            EmailMessage(
                subject=subject, body=content, from_email=settings.DEFAULT_FROM_EMAIL,
                to=[notify], reply_to=[email],
            ).send()
        except Exception:
            import logging
            logging.getLogger(__name__).exception('Failed to email contact message')

    return Response({'message': "Thanks! We've received your message and will reply by email."}, status=201)
