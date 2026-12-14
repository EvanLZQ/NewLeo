"""Newsletter welcome coupon: built from the WelcomeCouponSettings singleton
and stored as an ordinary Coupon (same rules engine as every other coupon)."""
import datetime
import logging
import secrets

from django.db import IntegrityError, transaction

from . import coupon_rules
from .models import Coupon, WelcomeCouponSettings

logger = logging.getLogger(__name__)

# No 0/O/1/I/L: easy to read out or type from an email.
CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
CODE_LENGTH = 8
MAX_CODE_ATTEMPTS = 6


def generate_code(prefix):
    suffix = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    return f'{prefix}-{suffix}'


def _scope_fields(cfg):
    fields = {}
    if cfg.scope == 'frame':
        fields.update(frame_discount_type='Percentage',
                      frame_discount_amount=cfg.discount_percent)
    elif cfg.scope == 'lens':
        fields.update(lens_discount_type='Percentage',
                      lens_discount_amount=cfg.discount_percent)
    else:
        fields.update(order_discount_type='Percentage',
                      order_discount_amount=cfg.discount_percent)
    return fields


def issue_welcome_coupon(subscriber, cfg=None, now=None):
    """Create and attach the welcome coupon for `subscriber`.

    Must run inside the caller's transaction (the subscribe view's atomic
    block): if anything fails here the subscription is rolled back too.
    The Coupon snapshots the settings at issue time. Valid from today through
    today + validity_days (site timezone, both inclusive)."""
    cfg = cfg or WelcomeCouponSettings.load()
    today = coupon_rules.site_today(now)
    expire = today + datetime.timedelta(days=cfg.validity_days)
    last_error = None
    for _ in range(MAX_CODE_ATTEMPTS):
        code = generate_code(cfg.code_prefix)
        try:
            with transaction.atomic():  # savepoint: a code clash must not poison the outer tx
                coupon = Coupon.objects.create(
                    code=code,
                    description=f'Welcome offer: {cfg.discount_percent.normalize():f}% off your first order',
                    online=True,
                    valid_from=today,
                    expire_date=expire,
                    min_order_amount=cfg.min_order_amount,
                    max_discount_amount=cfg.max_discount_amount,
                    usage_limit_total=1,
                    usage_limit_per_customer=1,
                    stackable_with_bogo=cfg.stackable_with_bogo,
                    **_scope_fields(cfg),
                )
            break
        except IntegrityError as exc:
            last_error = exc
    else:
        raise last_error
    subscriber.coupon = coupon
    subscriber.save(update_fields=['coupon'])
    return coupon


def coupon_payload(coupon, cfg):
    """JSON shown on the page after a successful subscription."""
    return {
        'code': coupon.code,
        'expires_at': coupon.expire_date.isoformat(),
        'valid_from': coupon.valid_from.isoformat() if coupon.valid_from else None,
        'discount_percent': float(cfg.discount_percent),
        'valid_days': cfg.validity_days,
        'min_order_amount': (str(coupon.min_order_amount)
                             if coupon.min_order_amount is not None else None),
        'max_discount_amount': (str(coupon.max_discount_amount)
                                if coupon.max_discount_amount is not None else None),
        'scope': cfg.scope,
        'single_use': True,
        'email_queued': bool(cfg.send_email),  # the mail is sent right after commit
    }


def send_coupon_email_after_commit(subscriber_id, coupon_id):
    """Send the welcome-coupon email; stamp coupon_emailed_at only on success.
    Never raises (a mail outage must not break the subscription)."""
    from django.utils import timezone
    from Customer.email_service import send_welcome_coupon_email
    from .models import NewsletterSubscriber
    try:
        sub = NewsletterSubscriber.objects.get(pk=subscriber_id)
        coupon = Coupon.objects.get(pk=coupon_id)
        send_welcome_coupon_email(sub.email, coupon, WelcomeCouponSettings.load())
        NewsletterSubscriber.objects.filter(pk=sub.pk).update(
            coupon_emailed_at=timezone.now())
    except Exception:
        logger.exception('Failed to send the welcome coupon email')
