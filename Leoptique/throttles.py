"""Scoped rate limits for the public / abusable endpoints (audit P2-2).

* Rates live in settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'] (each can be
  overridden or switched off from the environment, see settings.py).
* The client is identified by Leoptique.client_ip.get_client_ip (the address
  our own nginx appended to X-Forwarded-For), not by DRF's NUM_PROXIES guess,
  so this agrees with the hand-written limiters in Customer/Order views.
* Counters live in the default cache (a database cache in production), so all
  gunicorn workers share them.
* Checkout confirmation (confirm_payment) is deliberately
  NOT throttled: a customer who has paid must always be able to finish.
"""
from rest_framework.throttling import SimpleRateThrottle

from .client_ip import get_client_ip


class SkipOnAccountMismatch:
    """P1-5: DRF runs throttles BEFORE the view, so a stale tab's request (its
    ``X-Expected-Account`` is another account than the signed-in one) would be
    charged to the signed-in account's quota before the view's guard answers 409
    (or get a 429 first). Mix this into a throttle ONLY for views whose guard
    refuses every such request unconditionally: it then neither counts the
    request nor blocks it, and the view returns the 409. Anonymous requests and
    requests without the header are throttled exactly as before.
    """

    def allow_request(self, request, view):
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            from Customer.account_guard import check_expected_account
            if check_expected_account(request) is not None:
                return True
        return super().allow_request(request, view)


class ClientRateThrottle(SimpleRateThrottle):
    """Per client IP (signed-in users: per account, so a shared office or
    university address does not make customers compete for one bucket)."""
    per_user = False

    def get_cache_key(self, request, view):
        user = getattr(request, 'user', None)
        if self.per_user and user is not None and user.is_authenticated:
            ident = f'user:{user.pk}'
        else:
            ident = f'ip:{get_client_ip(request)}'
        return self.cache_format % {'scope': self.scope, 'ident': ident}


class RegisterThrottle(ClientRateThrottle):
    scope = 'register'


class SubscribeThrottle(ClientRateThrottle):
    scope = 'subscribe'


class CouponBurstThrottle(ClientRateThrottle):
    scope = 'coupon_burst'


class CouponDayThrottle(ClientRateThrottle):
    scope = 'coupon_day'


class GuestPrescriptionThrottle(ClientRateThrottle):
    """Only signed-out POSTs (creating a saved prescription). The per-browser
    9-prescription cap keys on a cookie the client controls, so this per-IP
    limit is what bounds a client that keeps changing cookies."""
    scope = 'guest_prescription'

    def allow_request(self, request, view):
        user = getattr(request, 'user', None)
        if request.method != 'POST' or (user is not None and user.is_authenticated):
            return True
        return super().allow_request(request, view)


class CreatePendingThrottle(ClientRateThrottle):
    scope = 'create_pending'
    per_user = True


class GuardedCreatePendingThrottle(SkipOnAccountMismatch, CreatePendingThrottle):
    """Same bucket as CreatePendingThrottle, for the signed-in view that checks the expected account."""


class CompleteSetCreateThrottle(SkipOnAccountMismatch, ClientRateThrottle):
    scope = 'completeset_create'
    per_user = True


class PaypalAttemptThrottle(ClientRateThrottle):
    """begin_paypal_attempt / attach_paypal_order / paypal_attempt_status (guest)."""
    scope = 'paypal_attempt'
    per_user = True


class GuardedPaypalAttemptThrottle(SkipOnAccountMismatch, PaypalAttemptThrottle):
    """Signed-in variant: a stale tab's request is answered 409 account_changed by the view's guard
    without being charged to the signed-in account's quota (same pattern as GuardedCreatePendingThrottle)."""


class OceanAttemptThrottle(ClientRateThrottle):
    """Oceanpayment prepare / status (customer-facing; the notice and back callbacks are not throttled)."""
    scope = 'ocean_attempt'
    per_user = True


class GuardedOceanAttemptThrottle(SkipOnAccountMismatch, OceanAttemptThrottle):
    """A stale tab's request is answered 409 account_changed by the view's guard without being
    charged to the signed-in account's quota (same pattern as GuardedPaypalAttemptThrottle)."""
