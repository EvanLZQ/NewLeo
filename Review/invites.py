"""Review invitations after delivery.

Trigger: an order becomes due REVIEW_INVITE_DELAY_DAYS after it was first
marked DELIVERED or COMPLETE (the timestamp comes from Order.OrderStatusEvent,
written by Order/signals.py whenever staff change the status). The cron
command `send_review_invites` sends every due invitation; staff can also send
one immediately from the order admin. Both paths go through
send_invite_for_order(), which is idempotent: ReviewInvite is one row per
order, a row that was sent (or skipped) is never sent again, and a
conditional UPDATE "claims" the row so two overlapping runs can't both send.

Link security: the link carries a random 256-bit token
(secrets.token_urlsafe(32)); only its SHA-256 is stored. It works for
REVIEW_INVITE_LINK_DAYS after sending, only while the order is still
paid + delivered, and only for that order's own items.
"""
import hashlib
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.core.mail import EmailMultiAlternatives
from django.db.models import OuterRef, Q, Subquery
from django.template.loader import render_to_string
from django.utils import timezone, translation

from Order.models import OrderInfo, OrderStatusEvent

from .eligibility import DELIVERED_STATUSES, existing_review, order_delivered_items, review_owner_for_order
from .models import ReviewInvite, ReviewInviteOptOut
from .serializers import product_card

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
CLAIM_TIMEOUT = timedelta(minutes=30)
OPTOUT_SALT = 'review-invite-optout'
TOKEN_MIN_LEN, TOKEN_MAX_LEN = 30, 100


def site_url():
    return getattr(settings, 'SITE_BASE_URL', 'https://www.eyelovewear.com').rstrip('/')


def hash_token(raw):
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def invite_for_token(raw):
    """The sent, unexpired invitation for this link token, or None."""
    if not raw or not (TOKEN_MIN_LEN <= len(raw) <= TOKEN_MAX_LEN):
        return None
    invite = (ReviewInvite.objects.select_related('order', 'order__customer', 'order__address')
              .filter(token_hash=hash_token(raw), status=ReviewInvite.STATUS_SENT).first())
    if invite is None or invite.sent_at is None:
        return None
    if timezone.now() - invite.sent_at > timedelta(days=settings.REVIEW_INVITE_LINK_DAYS):
        return None
    order = invite.order
    if order.payment_status != 'PAID' or order.order_status not in DELIVERED_STATUSES:
        return None
    return invite


# ── Opt-out ──────────────────────────────────────────────────────────────────

def optout_token(email):
    return signing.dumps({'e': email.lower()}, salt=OPTOUT_SALT, compress=True)


def email_from_optout_token(token):
    try:
        return signing.loads(token, salt=OPTOUT_SALT).get('e') or None
    except (signing.BadSignature, AttributeError, TypeError):
        return None


def is_opted_out(email):
    return ReviewInviteOptOut.objects.filter(email=(email or '').lower()).exists()


# ── Selecting due orders ─────────────────────────────────────────────────────

def first_delivery_subquery():
    return Subquery(OrderStatusEvent.objects
                    .filter(order=OuterRef('pk'), status__in=DELIVERED_STATUSES)
                    .order_by('created_at').values('created_at')[:1])


def due_orders(*, delay_days, max_age_days, now=None):
    now = now or timezone.now()
    return (OrderInfo.objects
            .filter(payment_status='PAID', order_status__in=DELIVERED_STATUSES)
            .exclude(email='')
            .annotate(delivered_at=first_delivery_subquery())
            .filter(delivered_at__isnull=False,
                    delivered_at__lte=now - timedelta(days=delay_days),
                    delivered_at__gte=now - timedelta(days=max_age_days))
            .exclude(review_invite__status__in=[ReviewInvite.STATUS_SENT, ReviewInvite.STATUS_SKIPPED])
            .exclude(review_invite__attempts__gte=MAX_ATTEMPTS)
            .order_by('delivered_at'))


def items_to_review(order):
    """This order's delivered frames, one per product model, not yet reviewed."""
    customer, email = review_owner_for_order(order)
    seen, items = set(), []
    for item in order_delivered_items(order).prefetch_related('frame__productImage',
                                                              'frame__product__productInstance__productImage'):
        product = item.frame.product
        if product.id in seen:
            continue
        seen.add(product.id)
        if existing_review(product, customer=customer, email=email) is None:
            items.append(item)
    return items


# ── Sending ──────────────────────────────────────────────────────────────────

def build_invite_email(invite, raw_token, items):
    order = invite.order
    review_url = f'{site_url()}/review/invite/{raw_token}'
    first_name = ''
    if order.customer_id and order.customer.first_name:
        first_name = order.customer.first_name.strip()
    elif order.address_id and order.address.full_name:
        first_name = order.address.full_name.split()[0]
    products = []
    for item in items:
        card = product_card(item.frame.product, item.frame)
        card['review_url'] = f'{review_url}?item={item.id}'
        products.append(card)
    context = {
        'first_name': first_name,
        'order_number': order.order_number,
        'products': products,
        'review_url': review_url,
        'optout_url': f'{site_url()}/review/unsubscribe/{optout_token(invite.email)}',
        'site_url': site_url(),
        'link_days': settings.REVIEW_INVITE_LINK_DAYS,
    }
    names = [p['name'] for p in products]
    with translation.override('en'):
        subject = (f'How are your {names[0]} glasses?' if len(names) == 1
                   else 'How are your new Eyelovewear glasses?')
        text = render_to_string('review/email/invite.txt', context)
        html = render_to_string('review/email/invite.html', context)
        msg = EmailMultiAlternatives(subject=subject, body=text, from_email=settings.REVIEW_INVITE_FROM_EMAIL,
                                     to=[invite.email],
                                     headers={'List-Unsubscribe': f"<{context['optout_url']}>"})
        msg.attach_alternative(html, 'text/html')
    return msg


def _skip(invite, reason):
    ReviewInvite.objects.filter(pk=invite.pk).update(
        status=ReviewInvite.STATUS_SKIPPED, skip_reason=reason, claimed_at=None, updated_at=timezone.now())
    return f'skipped:{reason}'


def send_invite_for_order(order, *, delivered_at=None, dry_run=False):
    """Send this order's invitation unless it was already sent/skipped.

    Returns 'sent', 'dry-run', 'already', 'busy', 'not-eligible',
    'skipped:<reason>' or 'failed'.
    """
    if order.payment_status != 'PAID' or order.order_status not in DELIVERED_STATUSES or not order.email:
        return 'not-eligible'
    if delivered_at is None:
        delivered_at = (OrderStatusEvent.objects.filter(order=order, status__in=DELIVERED_STATUSES)
                        .order_by('created_at').values_list('created_at', flat=True).first())
    if dry_run:
        invite = ReviewInvite.objects.filter(order=order).first()
        return 'already' if invite and invite.status in (ReviewInvite.STATUS_SENT, ReviewInvite.STATUS_SKIPPED) \
            else 'dry-run'

    invite, _ = ReviewInvite.objects.get_or_create(
        order=order, defaults={'email': order.email.strip().lower(), 'delivered_at': delivered_at})
    if invite.status in (ReviewInvite.STATUS_SENT, ReviewInvite.STATUS_SKIPPED):
        return 'already'
    now = timezone.now()
    claimed = (ReviewInvite.objects
               .filter(pk=invite.pk, status__in=[ReviewInvite.STATUS_PENDING, ReviewInvite.STATUS_FAILED])
               .filter(Q(claimed_at__isnull=True) | Q(claimed_at__lt=now - CLAIM_TIMEOUT))
               .update(claimed_at=now))
    if not claimed:
        return 'busy'
    invite.refresh_from_db()

    if is_opted_out(invite.email):
        return _skip(invite, 'opted_out')
    items = items_to_review(order)
    if not items:
        return _skip(invite, 'nothing_to_review')

    raw = secrets.token_urlsafe(32)
    try:
        msg = build_invite_email(invite, raw, items)
        msg.send()
    except Exception as exc:  # network / provider error: retried next run
        logger.exception('Review invite for order %s failed', order.order_number)
        ReviewInvite.objects.filter(pk=invite.pk).update(
            status=ReviewInvite.STATUS_FAILED, attempts=invite.attempts + 1,
            last_error=str(exc)[:1000], claimed_at=None, updated_at=timezone.now())
        return 'failed'
    ReviewInvite.objects.filter(pk=invite.pk).update(
        status=ReviewInvite.STATUS_SENT, token_hash=hash_token(raw), sent_at=timezone.now(),
        attempts=invite.attempts + 1, last_error='', claimed_at=None, delivered_at=delivered_at,
        updated_at=timezone.now())
    logger.info('Review invite sent for order %s to %s', order.order_number, invite.email)
    return 'sent'
