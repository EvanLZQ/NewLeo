"""Scoped rate limits for the public / abusable endpoints (audit P2-2).

* Rates live in settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'] (each can be
  overridden or switched off from the environment, see settings.py).
* The client is identified by Leoptique.client_ip.get_client_ip (the address
  our own nginx appended to X-Forwarded-For), not by DRF's NUM_PROXIES guess,
  so this agrees with the hand-written limiters in Customer/Order views.
* Counters live in the default cache (a database cache in production), so all
  gunicorn workers share them.
* Checkout confirmation (confirm_payment / attach_paypal_order) is deliberately
  NOT throttled: a customer who has paid must always be able to finish.
"""
from rest_framework.throttling import SimpleRateThrottle

from .client_ip import get_client_ip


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


class CompleteSetCreateThrottle(ClientRateThrottle):
    scope = 'completeset_create'
    per_user = True
