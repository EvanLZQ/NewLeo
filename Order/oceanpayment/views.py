"""HTTP layer of the Oceanpayment integration (thin; rules live in service.py).

* capabilities / prepare / status: JSON, session auth (member or guest), throttled.
* notice / back: Oceanpayment's own callbacks: csrf-exempt, no session auth, plain Django views
  (the notice body is XML, which DRF's default parsers refuse).
OCEANPAYMENT_ENABLED is the kill switch for NEW payments only (capabilities / prepare fail
closed while it is false). notice / back / status keep working for attempts already in flight as
long as the credentials are configured (503 only when they are not), so turning checkout off
never strands a payment a customer already made. ``capabilities`` always answers 200.
"""
import json
import logging
import re
from io import BytesIO
from urllib.parse import parse_qsl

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


BACK_MAX_BYTES = 16 * 1024           # the real body is a few hundred bytes of fixed fields
BACK_MAX_FIELDS = 100
BACK_LOG_CHARS = 4096

# Diagnostic log of the browser-return body: ALLOWLIST only. The body is parsed first (percent
# decoding, JSON escapes, multipart), then only the fields below are logged WITH their value;
# every other field is logged by NAME only, value ``***``. Unparseable bodies log metadata only.
_LOG_SAFE_FIELDS = frozenset((
    'order_number', 'payment_id', 'payment_status', 'payment_details', 'order_currency',
    'order_amount', 'payment_country', 'notice_type', 'response_type', 'methods',
    'card_type', 'card_scheme', 'payment_authtype',
))
_SAFE_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_.\-\[\]]{0,63}')
# 12+ digits, ignoring single spaces / dashes between them
_DIGIT_RUN = re.compile(r'\d(?:[ \-]?\d){11,}')
_ORDER_REF = re.compile(r'ELW-\d{8}-\d{6}(?:-[A-Z0-9]{6})?')


def _mask_digits(value):
    return _DIGIT_RUN.sub('***', value)


def _safe_value(name, value):
    value = ''.join(c if c.isprintable() else '?' for c in str(value))[:120]
    if name == 'order_number' and _ORDER_REF.fullmatch(value):
        return value                      # our own reference: 14 digits, but not a card number
    return _mask_digits(value)


def parse_any_fields(raw, content_type):
    """(fields, outcome) for LOGGING only: parses form / JSON / multipart leniently (any field
    names, not just the recognised ones). outcome is 'multipart' | 'json' | 'form' | 'unparsed'."""
    ctype = (content_type or '').split(';')[0].strip().lower()
    if not raw:
        return {}, 'empty'

    def as_multipart():
        try:
            from django.http.multipartparser import MultiPartParser
            post, _files = MultiPartParser(
                {'CONTENT_TYPE': content_type, 'CONTENT_LENGTH': len(raw)}, BytesIO(raw),
                [], 'utf-8').parse()
            return _flat(post)
        except Exception:
            return {}

    def as_json():
        try:
            data = json.loads(raw.decode('utf-8-sig', 'replace'))
        except ValueError:
            return {}
        return _flat(data) if isinstance(data, dict) else {}

    def as_form():
        if b'=' not in raw:
            return {}
        try:
            pairs = parse_qsl(raw.decode('utf-8', 'replace'), keep_blank_values=True,
                              max_num_fields=BACK_MAX_FIELDS)
        except ValueError:
            return {}
        return _flat(dict(pairs))

    order = []
    if ctype == 'multipart/form-data':
        order.append(('multipart', as_multipart))
    order += [('json', as_json), ('form', as_form)] if 'json' in ctype \
        else [('form', as_form), ('json', as_json)]
    for outcome, parse in order:
        fields = parse()
        if fields:
            return fields, outcome
    return {}, 'unparsed'


def sanitize_raw_body(raw, content_type=''):
    """Log-safe summary of a request body (allowlist; see above). Never raises. Lossy by design:
    used ONLY for the audit log line, never for processing."""
    if isinstance(raw, str):
        raw = raw.encode('utf-8', 'replace')
    raw = bytes(raw or b'')
    try:
        fields, outcome = parse_any_fields(raw, content_type)
    except Exception:
        fields, outcome = {}, 'unparsed'
    parts = []
    for name, value in fields.items():
        key = name.strip().lower()
        if key in _LOG_SAFE_FIELDS and _SAFE_NAME.fullmatch(name.strip()):
            parts.append('%s=%s' % (key, _safe_value(key, value)))
        elif _SAFE_NAME.fullmatch(name) and not _DIGIT_RUN.search(name):
            parts.append('%s=***' % name)
        else:
            parts.append('<field>=***')          # a name that is itself odd / data-like
    text = '&'.join(parts) if parts else '(no fields)'
    text = '[%s, %d bytes, %d fields] %s' % (outcome, len(raw), len(fields), text)
    return text[:BACK_LOG_CHARS] + ('...[cut]' if len(text) > BACK_LOG_CHARS else '')


def _ctype_label(value):
    base = (value or '').split(';')[0].strip().lower()[:40]
    return base if re.fullmatch(r'[a-z0-9.+/\-]*', base) else '?'


class _BodyTooLarge(Exception):
    pass


def _read_bounded(request):
    try:
        declared = int(request.META.get('CONTENT_LENGTH') or 0)
    except ValueError:
        declared = 0
    if declared > BACK_MAX_BYTES:
        raise _BodyTooLarge()
    raw = request.read(BACK_MAX_BYTES + 1)
    if len(raw) > BACK_MAX_BYTES:
        raise _BodyTooLarge()
    return raw


def _flat(mapping):
    """{str: str} from a form / JSON mapping (scalars only, bounded)."""
    out = {}
    for key, value in list(mapping.items())[:BACK_MAX_FIELDS]:
        if isinstance(value, (list, tuple)):
            value = value[0] if value else ''
        if value is None:
            value = ''
        if isinstance(value, (dict, list)):
            continue
        out[str(key)[:100]] = str(value)
    return out


def _recognised(fields):
    return 'order_number' in fields or 'signValue' in fields or 'payment_status' in fields


def parse_back_body(raw, content_type):
    """Fields of the browser-return body. Oceanpayment sends a form POST but does not promise the
    Content-Type, so: multipart is parsed as multipart; JSON content-type tries JSON first;
    everything else (including a missing / odd type) tries form first, then JSON. A candidate
    only counts when it contains one of the fixed result fields. Returns {} when nothing fits."""
    ctype = (content_type or '').split(';')[0].strip().lower()
    if ctype == 'multipart/form-data':
        try:
            from django.http.multipartparser import MultiPartParser
            post, _files = MultiPartParser(
                {'CONTENT_TYPE': content_type, 'CONTENT_LENGTH': len(raw)}, BytesIO(raw),
                [], 'utf-8').parse()
            fields = _flat(post)
        except Exception:
            fields = {}
        if _recognised(fields):
            return fields

    def as_form():
        try:
            pairs = parse_qsl(raw.decode('utf-8', 'replace'), keep_blank_values=True,
                              max_num_fields=BACK_MAX_FIELDS)
        except ValueError:
            return {}
        return _flat(dict(pairs))

    def as_json():
        try:
            data = json.loads(raw.decode('utf-8-sig', 'replace'))
        except ValueError:
            return {}
        return _flat(data) if isinstance(data, dict) else {}

    for parse in ((as_json, as_form) if 'json' in ctype else (as_form, as_json)):
        fields = parse()
        if _recognised(fields):
            return fields
    return {}


@csrf_exempt
@require_POST
def back(request):
    """Browser return (``backUrl`` POST after 3-D Secure). Informational only: it verifies and
    records, never marks an order paid, and redirects (303) to the storefront result page, which
    polls ``status``. The redirect target comes from settings, never from the request.

    Oceanpayment's sync return is a form POST but it does not promise the Content-Type, so the
    body is read once (bounded: 413 above BACK_MAX_BYTES), logged in sanitised form BEFORE the
    signature check, and parsed as form or JSON."""
    if not config.processing_ready():
        return _plain('disabled', 503)
    try:
        raw = _read_bounded(request)
    except _BodyTooLarge:
        logger.warning('Oceanpayment back rejected: body larger than %d bytes', BACK_MAX_BYTES)
        return _plain('payload too large', 413)
    logger.info('Oceanpayment back body (allowlisted fields only, content-type %r): %s',
                _ctype_label(request.META.get('CONTENT_TYPE')),
                sanitize_raw_body(raw, request.META.get('CONTENT_TYPE')))
    fields = parse_back_body(raw, request.META.get('CONTENT_TYPE'))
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
