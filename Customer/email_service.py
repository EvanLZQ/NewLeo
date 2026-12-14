import logging

from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.conf import settings
from django.utils import translation

from Order.service.order_service import FREE_SHIPPING_MAX_PAIRS, FREE_SHIPPING_THRESHOLD

logger = logging.getLogger(__name__)

SITE_URL = 'https://www.eyelovewear.com'

WELCOME_SUBJECT = 'Welcome to Eyelovewear — Glasses Your Eyes Love to Wear'
# Mirrors the live rule in Order/service/order_service.py:
# free when subtotal >= FREE_SHIPPING_THRESHOLD and pairs < FREE_SHIPPING_MAX_PAIRS.
WELCOME_SHIPPING_FOOTNOTE = (
    f'*Free standard shipping on US orders of ${FREE_SHIPPING_THRESHOLD:.0f}+ '
    f'(up to {FREE_SHIPPING_MAX_PAIRS - 1} pairs).'
)


def send_welcome_email(customer) -> None:
    """Send a welcome email after a new user registers."""
    if not customer.email:
        logger.warning('send_welcome_email: customer has no email — skipped.')
        return

    first_name = (customer.first_name or '').strip() or 'there'

    context = {
        'customer':          customer,
        'first_name':        first_name,
        'site_url':          SITE_URL,
        'shipping_footnote': WELCOME_SHIPPING_FOOTNOTE,
    }

    with translation.override('en'):
        subject      = WELCOME_SUBJECT
        html_content = render_to_string('email/welcome.html', context)
        text_content = (
            f'Hi {first_name},\n\n'
            'Thanks for joining us.\n\n'
            'We built Eyelovewear for people who need prescription vision correction, '
            'spend lots of time on screens, and want glasses that look as good as they feel.\n\n'
            f'✨ Shop our curated frames: {SITE_URL}/products\n'
            f'✨ Try on instantly with AI Try-On: {SITE_URL}/products\n'
            f'✨ Explore our Digital Relax strain-relief lenses: {SITE_URL}/ourLens\n\n'
            'All orders ship free within the US*, backed by our 30-Day Wear Test.\n\n'
            'If you have questions about your prescription, PD measurement or lens options, '
            'our support team is here to help.\n\n'
            'Happy shopping,\n'
            'The Eyelovewear Team\n\n'
            f'{WELCOME_SHIPPING_FOOTNOTE}\n'
        )

        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[customer.email],
        )
        msg.attach_alternative(html_content, 'text/html')
        msg.send()
    logger.info('Welcome email sent to user %s', customer.pk)


def send_newsletter_confirmation(email: str) -> None:
    """Send a subscription confirmation email to a new newsletter subscriber."""
    if not email:
        return

    context = {
        'email':    email,
        'site_url': SITE_URL,
    }

    with translation.override('en'):
        subject      = "You're subscribed to Eyelovewear updates!"
        html_content = render_to_string('email/newsletter_welcome.html', context)
        text_content = (
            f"You've subscribed to Eyelovewear newsletter updates.\n\n"
            f"Browse our collection at {SITE_URL}/products"
        )

        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[email],
        )
        msg.attach_alternative(html_content, 'text/html')
        msg.send()
    logger.info('Newsletter confirmation sent')


def _scope_phrase(scope):
    return {'frame': 'frames', 'lens': 'lenses'}.get(scope, 'your order')


def send_welcome_coupon_email(email: str, coupon, cfg) -> None:
    """Email a newsletter subscriber their one-time welcome coupon.

    Sent from the same address as every other site email
    (settings.DEFAULT_FROM_EMAIL); replies go to hello@. Raises on failure so
    the caller can avoid recording coupon_emailed_at."""
    if not email:
        return
    percent = f'{cfg.discount_percent.normalize():f}'
    expires = coupon.expire_date
    expires_text = f'{expires.strftime("%B")} {expires.day}, {expires.year}'
    min_order = coupon.min_order_amount
    max_discount = coupon.max_discount_amount
    scope_text = _scope_phrase(cfg.scope)
    context = {
        'email':        email,
        'code':         coupon.code,
        'percent':      percent,
        'expires_text': expires_text,
        'min_order':    f'{min_order:.2f}' if min_order else None,
        'max_discount': f'{max_discount:.2f}' if max_discount else None,
        'scope_text':   scope_text,
        'site_url':     SITE_URL,
    }
    lines = [
        f'Thanks for subscribing to Eyelovewear! Here is your code for {percent}% off {scope_text}.',
        '',
        f'Your code: {coupon.code}',
        f'Valid through: {expires_text}',
        'One-time use, on your first order, with this email address.',
    ]
    if min_order:
        lines.append(f'Minimum order: ${min_order:.2f} (before shipping).')
    if max_discount:
        lines.append(f'Maximum discount: ${max_discount:.2f}.')
    lines += [
        '',
        'How to use it: add your glasses to the cart, then enter the code in the '
        '"Coupon" box at checkout (use the same email address you subscribed with).',
        '',
        f'Shop now: {SITE_URL}/products',
        '',
        'Questions? Just reply to this email.',
    ]
    with translation.override('en'):
        subject = f'Your {percent}% off code from Eyelovewear'
        html_content = render_to_string('email/newsletter_coupon.html', context)
        msg = EmailMultiAlternatives(
            subject=subject,
            body='\n'.join(lines),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[email],
            reply_to=[settings.NEWSLETTER_REPLY_TO],
        )
        msg.attach_alternative(html_content, 'text/html')
        msg.send()
    logger.info('Welcome coupon email sent')


def send_password_reset_code(email: str, code: str, first_name: str = '') -> None:
    """Send a 6-digit password reset verification code."""
    if not email:
        logger.warning('send_password_reset_code: no email — skipped.')
        return

    display_name = first_name or 'there'

    context = {
        'code':       code,
        'first_name': display_name,
        'site_url':   SITE_URL,
    }

    with translation.override('en'):
        subject      = 'Your Eyelovewear Password Reset Code'
        html_content = render_to_string('email/password_reset.html', context)
        text_content = (
            f'Hi {display_name},\n\n'
            f'Your password reset verification code is: {code}\n\n'
            f'This code expires in 10 minutes. If you did not request this, '
            f'you can safely ignore this email.\n\n'
            f'— Eyelovewear'
        )

        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[email],
        )
        msg.attach_alternative(html_content, 'text/html')
        msg.send()
    logger.info('Password reset code sent')
