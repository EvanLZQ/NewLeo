"""HTTP layer of the Oceanpayment integration (thin; rules live in service.py).

* capabilities / prepare / status: JSON, session auth (member or guest), throttled.
* notice / back: Oceanpayment's own callbacks: csrf-exempt, no session auth, plain Django views
  (the notice body is XML, which DRF's default parsers refuse).
OCEANPAYMENT_ENABLED is the kill switch for NEW payments only (capabilities / prepare fail
closed while it is false). notice / back / status keep working for attempts already in flight as
long as the credentials are configured (503 only when they are not), so turning checkout off
never strands a payment a customer already made. ``capabilities`` always answers 200.
"""
import logging

from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework import status as http
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import (
    api_view, authentication_classes, permission_classes, throttle_classes)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from Customer.account_guard import guard_expected_account
from Leoptique.client_ip import get_client_ip
from Leoptique.throttles import GuardedOceanAttemptThrottle
from Order.models import OceanPaymentAttempt, OrderInfo

from . import config, service
from .access import owned_orders_q
from .xml_parser import XmlRejected, parse_flat_xml

logger = logging.getLogger(__name__)

DISABLED_BODY = {'code': 'oceanpayment_disabled', 'error': 'Card payments are not available.',
                 'detail': 'Card payments are not available.'}


def _plain(text, status=200):
    return HttpResponse(text, status=status, content_type='text/plain')


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def capabilities(request):
    """What the storefront may offer. No secrets; ``enabled`` is the server-side kill switch."""
    ready = config.ready()
    response = Response({
        'enabled': ready,
        'environment': config.environment() if ready else None,
        'methods': [config.METHOD_CARD] if ready else [],
        'card_brands': config.CARD_BRANDS if ready else [],
    })
    response['Cache-Control'] = 'no-store'
    return response


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
@throttle_classes([GuardedOceanAttemptThrottle])
@guard_expected_account
def prepare(request):
    """POST {order_id, idempotency_key, billing?}: register a card attempt for the caller's
    order and return the signed parameters for ``Oceanpayment.checkout()``. The amount is always
    recomputed on the server; nothing the client sends can change it. Never returns the secure
    code."""
    if not config.ready():
        return Response(DISABLED_BODY, status=http.HTTP_503_SERVICE_UNAVAILABLE)
    data = request.data if isinstance(request.data, dict) else {}
    try:
        body = service.prepare_attempt(
            owned_orders_q(request), data.get('order_id'), data, get_client_ip(request))
    except service.ServiceError as exc:
        return Response(exc.body(), status=exc.http_status)
    response = Response(body)
    response['Cache-Control'] = 'no-store'
    return response


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
@throttle_classes([GuardedOceanAttemptThrottle])
@guard_expected_account
def status(request, attempt_id):
    """Minimal, ownership-checked status of one attempt (read only; never settles anything)."""
    if not config.processing_ready():
        return Response(DISABLED_BODY, status=http.HTTP_503_SERVICE_UNAVAILABLE)
    attempt = OceanPaymentAttempt.objects.select_related('order').filter(pk=attempt_id).first()
    if attempt is None or not OrderInfo.objects.filter(
            owned_orders_q(request), pk=attempt.order_id).exists():
        return Response({'code': 'attempt_not_found', 'error': 'Not found'},
                        status=http.HTTP_404_NOT_FOUND)
    response = Response(service.status_body(attempt))
    response['Cache-Control'] = 'no-store'
    return response


@csrf_exempt
@require_POST
def notice(request):
    """Oceanpayment webhook (``noticeUrl``). Answers exactly ``receive-ok`` once the message has
    been dealt with (including forged / unusable ones, which are dropped), and 500 when a
    verified message could not be processed (database trouble), so Oceanpayment redelivers.
    A verified notice is evidence only: it is settled through a server-to-server status query."""
    if not config.processing_ready():
        return _plain('disabled', 503)
    if int(request.META.get('CONTENT_LENGTH') or 0) > 64 * 1024:
        logger.warning('Oceanpayment notice rejected: body too large')
        return _plain(service.ACK)
    body = request.read(64 * 1024 + 1)
    try:
        _root, fields = parse_flat_xml(body, root='response')
    except XmlRejected as exc:
        logger.warning('Oceanpayment notice rejected: %s', exc)
        return _plain(service.ACK)
    try:
        service.handle_notice(fields)
    except Exception:
        logger.exception('Oceanpayment notice processing failed (will be redelivered)')
        return _plain('error', 500)
    return _plain(service.ACK)


@csrf_exempt
@require_POST
def back(request):
    """Browser return (``backUrl`` POST after 3-D Secure). Informational only: it verifies and
    records, never marks an order paid, and redirects (303) to the storefront result page, which
    polls ``status``. The redirect target comes from settings, never from the request."""
    if not config.processing_ready():
        return _plain('disabled', 503)
    fields = {k: v for k, v in request.POST.items()}
    try:
        attempt_id = service.handle_back(fields)
    except Exception:
        logger.exception('Oceanpayment back processing failed')
        attempt_id = None
    url = settings.OCEANPAYMENT_RESULT_URL
    if attempt_id:
        url += ('&' if '?' in url else '?') + 'attempt=' + attempt_id
    response = HttpResponse(status=303)
    response['Location'] = url
    response['Cache-Control'] = 'no-store'
    return response
