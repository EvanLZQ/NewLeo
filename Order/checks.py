"""Configuration checks: PayPal deployment checks (``manage.py check --deploy``) and the
Oceanpayment fail-closed check (every ``manage.py check`` / start-up)."""
from django.conf import settings
from django.core.checks import Error, Warning, Tags, register


@register(Tags.security, deploy=True)
def paypal_deploy_checks(app_configs, **kwargs):
    problems = []
    if not settings.PAYPAL_MERCHANT_ID:
        problems.append(Error(
            'PAYPAL_MERCHANT_ID is not set.',
            hint='Without it PayPal payments cannot be proven to be made to this store; '
                 'v2 checkouts fail closed (payments.examine_purchase_unit).',
            id='order.E001'))
    if not settings.PAYPAL_REQUIRE_MERCHANT_ID:
        problems.append(Error(
            'PAYPAL_REQUIRE_MERCHANT_ID is false in a deployment.',
            hint='Leave it unset (defaults to true outside DEBUG).',
            id='order.E002'))
    if not settings.PAYPAL_REQUIRE_ORDER_BINDING:
        problems.append(Warning(
            'PAYPAL_REQUIRE_ORDER_BINDING is false: legacy (pre-binding) orders may settle '
            'without an order number. v2 checkouts always require the binding.',
            id='order.W001'))
    if not settings.PAYPAL_WEBHOOK_ID:
        problems.append(Warning(
            'PAYPAL_WEBHOOK_ID is not set: the PayPal webhook safety net is disabled.',
            id='order.W002'))
    if not getattr(settings, 'ADMINS', None):
        problems.append(Error(
            'ADMIN_ALERT_EMAILS is empty: nobody can be told about unmatched or '
            'review-needing PayPal payments.',
            hint='Set ADMIN_ALERT_EMAILS to monitored staff addresses; PayPal webhooks that '
                 'cannot be reported to staff are answered 503 and redelivered.',
            id='order.E003'))
    return problems


@register(Tags.security)
def oceanpayment_checks(app_configs, **kwargs):
    """With OCEANPAYMENT_ENABLED=true every required setting must be present and valid; the
    server then refuses to start (Error) instead of half-working. Values are never printed."""
    from .oceanpayment import config
    if not config.enabled():
        return []
    problems = [Error(text, id='order.E010',
                      hint='Set the OCEANPAYMENT_* environment variables, or set '
                           'OCEANPAYMENT_ENABLED=false.')
                for text in config.config_problems()]
    if not getattr(settings, 'ADMINS', None):
        problems.append(Warning(
            'ADMIN_ALERT_EMAILS is empty: nobody is told about card payments that need review.',
            id='order.W010'))
    return problems
