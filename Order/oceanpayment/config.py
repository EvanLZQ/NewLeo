"""Settings access for the Oceanpayment integration (one place, validated)."""
from django.conf import settings

HOSTS = {
    'sandbox': {'query': 'https://test-query.oceanpayment.com',
                'secure': 'https://test-secure.oceanpayment.com'},
    'production': {'query': 'https://query.oceanpayment.com',
                   'secure': 'https://secure.oceanpayment.com'},
}
QUERY_PATH = '/service/check/normal'
CARD_BRANDS = ['visa', 'mastercard', 'maestro', 'diners', 'discover']   # no AmEx / JCB
METHOD_CARD = 'card'
METHOD_NAME_CARD = 'Credit Card'    # `methods` field value (official method name)

# Settings that must be present (and the URLs that must be https) when the flag is on.
REQUIRED = ('OCEANPAYMENT_ACCOUNT', 'OCEANPAYMENT_TERMINAL_CARD', 'OCEANPAYMENT_SECURE_CODE_CARD',
            'OCEANPAYMENT_PUBLIC_KEY', 'OCEANPAYMENT_NOTICE_URL', 'OCEANPAYMENT_BACK_URL',
            'OCEANPAYMENT_RESULT_URL')
URL_SETTINGS = ('OCEANPAYMENT_NOTICE_URL', 'OCEANPAYMENT_BACK_URL', 'OCEANPAYMENT_RESULT_URL')


def enabled():
    return bool(getattr(settings, 'OCEANPAYMENT_ENABLED', False))


def environment():
    return getattr(settings, 'OCEANPAYMENT_ENV', 'sandbox')


def config_problems():
    """Human-readable list of what is missing / invalid (empty = usable). Never includes values."""
    problems = []
    if environment() not in HOSTS:
        problems.append("OCEANPAYMENT_ENV must be 'sandbox' or 'production'")
    for name in REQUIRED:
        if not str(getattr(settings, name, '') or '').strip():
            problems.append('%s is not set' % name)
    for name in URL_SETTINGS:
        value = str(getattr(settings, name, '') or '')
        if value and not value.startswith('https://'):
            problems.append('%s must be an https:// URL' % name)
    if environment() == 'production':
        for name in URL_SETTINGS:
            value = str(getattr(settings, name, '') or '')
            if any(h in value for h in ('localhost', '127.0.0.1', 'ngrok', 'trycloudflare')):
                problems.append('%s must be a public production URL' % name)
    return problems


def ready():
    """Enabled AND configured: the only state in which NEW payments may be prepared."""
    return enabled() and not config_problems()


def processing_ready():
    """Configured (flag on or off): notice / back / status / reconcile keep working for
    attempts already in flight even after the OCEANPAYMENT_ENABLED kill switch is turned off."""
    return not config_problems()


def auto_release_enabled():
    return bool(getattr(settings, 'OCEANPAYMENT_AUTO_RELEASE_ENABLED', False))


def account():
    return settings.OCEANPAYMENT_ACCOUNT


def terminal():
    return settings.OCEANPAYMENT_TERMINAL_CARD


def secure_code():
    return settings.OCEANPAYMENT_SECURE_CODE_CARD


def query_url():
    return HOSTS[environment()]['query'] + QUERY_PATH
