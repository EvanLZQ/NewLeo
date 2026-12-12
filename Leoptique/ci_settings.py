"""Settings for the GitHub Actions test run (.github/workflows/tests.yml).

The normal settings read .env and talk to a real mail provider; CI has neither.
Everything else (database cache, throttle rates, CORS) is the production
configuration on purpose, so the suite exercises what runs live.
"""
from .settings import *  # noqa: F401,F403

DEBUG = False
SECURE_SSL_REDIRECT = False
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
ALLOWED_HOSTS = ['*']
MEDIA_ROOT = '/tmp/elw-ci-media'
PRIVATE_MEDIA_ROOT = '/tmp/elw-ci-private-media'
STATIC_ROOT = '/tmp/elw-ci-static'
