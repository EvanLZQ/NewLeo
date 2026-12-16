"""DRF exception handler (audit P2-2 / P2-9).

* 429: JSON that also carries an `error` string. The storefront shows
  `data.error` for most failed calls, so a throttled customer sees a sentence
  instead of a blank failure. DRF's own `detail` and Retry-After header stay.
* Anything DRF does not recognise (a bug, a malformed payload that slipped
  past validation): log it with the traceback (the `elw.errors` logger mails
  ADMINS) and answer a generic JSON 500, never the exception text.
* Every 4xx DRF already produced is returned exactly as before.
"""
import logging

from rest_framework import status
from rest_framework.exceptions import NotAuthenticated, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

errors_logger = logging.getLogger('elw.errors')

GENERIC_500 = {'error': 'Something went wrong on our side. Please try again in a moment.'}


def api_exception_handler(exc, context):
    response = drf_exception_handler(exc, context)
    if response is not None:
        if response.status_code == status.HTTP_429_TOO_MANY_REQUESTS and isinstance(response.data, dict):
            response.data.setdefault('error', 'Too many requests. Please wait a minute and try again.')
        if response.status_code == status.HTTP_403_FORBIDDEN and isinstance(response.data, dict):
            # Stable machine-readable codes so the storefront need not match
            # English text (additive; the other keys stay as they were).
            if isinstance(exc, NotAuthenticated):
                response.data.setdefault('code', 'not_authenticated')
            elif isinstance(exc, PermissionDenied) and str(getattr(exc, 'detail', '')).startswith('CSRF Failed'):
                response.data.setdefault('code', 'csrf_failed')
        return response

    request = context.get('request')
    view = context.get('view')
    errors_logger.error(
        'Unhandled API error in %s %s',
        getattr(request, 'method', '?'), getattr(request, 'path', '?'),
        exc_info=(type(exc), exc, exc.__traceback__),
        extra={'view': view.__class__.__name__ if view is not None else None},
    )
    return Response(GENERIC_500, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
