"""Optional ``X-Expected-Account`` guard (P1-5 option C).

The storefront sends the id of the account its page believes is signed in. Cookies are shared by every tab of a
browser, so when another tab signs out and signs in as someone else, this tab's next write would otherwise land
under the new account. With the header present and different from the authenticated user, the request is refused
with 409 ``{"code": "account_changed"}`` BEFORE anything is written. Header absent = old behaviour.
"""
import functools

from rest_framework import status
from rest_framework.response import Response

HEADER = 'HTTP_X_EXPECTED_ACCOUNT'
CODE = 'account_changed'

MESSAGE = 'Your account was changed in another tab. Please refresh the page.'


def account_changed_response(reason='switched'):
    return Response({'code': CODE, 'reason': reason, 'error': MESSAGE}, status=status.HTTP_409_CONFLICT)


MAX_DIGITS = 18


def check_expected_account(request, allow_anonymous=False):
    """None when the request may proceed, else the 409 response.

    Header absent = old behaviour. Present but blank / not a plain bounded integer = refused (malformed).
    ``allow_anonymous``: a session that is already signed out is not an account switch (used by logout, which
    is idempotent); only a *different live account* is refused.
    """
    raw = request.META.get(HEADER)
    if raw is None:
        return None
    raw = str(raw).strip()
    user = getattr(request, 'user', None)
    if not (raw.isascii() and raw.isdigit() and len(raw) <= MAX_DIGITS):
        return account_changed_response('malformed')
    if user is None or not user.is_authenticated:
        return None if allow_anonymous else account_changed_response('signed_out')
    if int(raw) != user.pk:
        return account_changed_response('switched')
    return None


def guard_expected_account(view=None, *, allow_anonymous=False):
    """Decorator for a DRF function view (apply BELOW ``@api_view``). Usable bare or with options."""
    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(request, *args, **kwargs):
            refused = check_expected_account(request, allow_anonymous=allow_anonymous)
            if refused is not None:
                return refused
            return fn(request, *args, **kwargs)
        return wrapper
    return decorate(view) if view is not None else decorate
