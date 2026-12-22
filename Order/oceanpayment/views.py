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


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([AllowAny])
@throttle_classes([GuardedOceanAttemptThrottle])
@guard_expected_account
def resume(request, attempt_id):
    """Read-only: the attempt status plus, only when a new card attempt on the SAME unpaid order is
    allowed (``retry_allowed``), a snapshot of that order for the checkout to resume. Same
    ownership check as ``status``; never settles, releases or cancels anything."""
    if not config.processing_ready():
        return Response(DISABLED_BODY, status=http.HTTP_503_SERVICE_UNAVAILABLE)
    attempt = OceanPaymentAttempt.objects.select_related(
        'order', 'order__address', 'order__coupon_used').filter(pk=attempt_id).first()
    if attempt is None or not OrderInfo.objects.filter(
            owned_orders_q(request), pk=attempt.order_id).exists():
        return Response({'code': 'attempt_not_found', 'error': 'Not found'},
                        status=http.HTTP_404_NOT_FOUND)
    response = Response(service.resume_body(attempt))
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

# Diagnostic log of the browser-return body: ALLOWLIST only, for names AND values. The body is
# parsed first (percent decoding, JSON escapes, multipart). A field NAME is logged only when it is
# on the documented Oceanpayment field list (_KNOWN_FIELDS); any other name is logged as
# ``<field>=***``. A VALUE is logged only for the fields in _VALUE_FORMATS and only when it matches
# that field's strict format; everything else (including every known-but-sensitive or free-text
# field such as payment_details, card data, billing data, signValue) is logged as ``***``.
# Field diagnostics are emitted only when the body parsed to at least one recognised Oceanpayment
# result field; otherwise only metadata (byte count, content-type label) is logged.
_KNOWN_FIELDS = {n.lower(): n for n in (
    # result / identification fields (values may be logged, see _VALUE_FORMATS)
    'order_number', 'payment_id', 'payment_status', 'payment_details', 'order_currency',
    'order_amount', 'payment_country', 'notice_type', 'response_type', 'methods', 'card_type',
    'card_scheme', 'payment_authtype',
    # other documented fields: logged by name, value always masked
    'account', 'terminal', 'signValue', 'order_notes', 'payment_amount', 'payment_currency',
    'payment_solutions', 'payment_risk', 'payment_dateTime', 'payment_authType', 'pages',
    'backUrl', 'noticeUrl', 'card_number', 'card_exp_month', 'card_exp_year', 'cvv',
    'card_security_code', 'card_country', 'card_bank', 'card_holder', 'card_issuer',
    'billing_firstName', 'billing_lastName', 'billing_email', 'billing_phone',
    'billing_country', 'billing_state', 'billing_city', 'billing_address', 'billing_zip',
    'ship_firstName', 'ship_lastName', 'ship_email', 'ship_phone', 'ship_country',
    'ship_state', 'ship_city', 'ship_addr', 'ship_zip', 'productName', 'productSku',
    'productNum', 'productPrice', 'customer_ip', 'customer_email', 'ip', 'lang', 'language',
    'order_remark', 'return_url', 'error_code', 'error_message', 'errorCode', 'errorMessage',
)}
# at least one of these (lower-case) must be present for field diagnostics to be emitted
_RECOGNISED_LOG_FIELDS = frozenset((
    'order_number', 'payment_id', 'payment_status', 'signvalue', 'account', 'terminal'))
_ORDER_REF = re.compile(r'ELW-\d{8}-[A-Z0-9]{6}(?:-[A-Z0-9]{6})?')
# Token fields: a SINGLE short token (no spaces), or one of the enumerated multi-word values seen in
# the sandbox/docs. Anything else (e.g. a person's "First Last") is masked. Values are logged
# before signature verification, so they are untrusted.
_TOKEN = re.compile(r'[A-Za-z0-9_\-]{1,24}')
_KNOWN_MULTIWORD = frozenset((
    'credit card', 'debit card', 'american express', 'diners club', 'union pay', 'china union pay',
    'master card', 'mastercard credit', 'apple pay', 'google pay', 'pay pal'))
_VALUE_FORMATS = {
    'order_number': _ORDER_REF,
    'payment_id': re.compile(r'[A-Za-z0-9]{1,32}'),   # further card-shape checks in _safe_value
    'payment_status': re.compile(r'-?\d{1,3}|[A-Za-z_]{1,16}'),
    'order_currency': re.compile(r'[A-Za-z]{3}'),
    'order_amount': re.compile(r'\d{1,9}(?:\.\d{1,4})?'),
    'payment_country': re.compile(r'[A-Za-z]{2,3}'),
    'notice_type': _TOKEN, 'response_type': _TOKEN, 'methods': _TOKEN, 'card_type': _TOKEN,
    'card_scheme': _TOKEN, 'payment_authtype': _TOKEN,
}
_TOKEN_FIELDS = frozenset(('notice_type', 'response_type', 'methods', 'card_type',
                           'card_scheme', 'payment_authtype'))
_SAFE_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_.\-\[\]]{0,63}')


def _luhn(digits):
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def _safe_value(key, value):
    """The value to log for allowlisted field ``key``: it as it is when it fits that field's
    strict format, else ``***``."""
    pattern = _VALUE_FORMATS.get(key)
    if pattern is None or not isinstance(value, str):
        return '***'
    if key in _TOKEN_FIELDS:
        if value.lower() in _KNOWN_MULTIWORD:
            return value
        if not pattern.fullmatch(value) or sum(c.isdigit() for c in value) > 4:
            return '***'                   # no spaces / free text / many digits in a short token
        return value
    if not pattern.fullmatch(value):
        return '***'
    if key == 'payment_id':
        digits = ''.join(c for c in value if c.isdigit())
        if len(digits) >= 12 or re.search(r'\d{12,}', value):
            return '***'                   # card-number-shaped anywhere in the id
        if digits and (value.isdigit() or len(digits) >= 8) and _luhn(digits):
            return '***'                   # Luhn-valid digits (whole id, or embedded in letters)
    return value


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
        except (ValueError, RecursionError):
            return {}
        return _flat(data) if isinstance(data, dict) else {}

    def as_form():
        if b'=' not in raw:
            return {}
        if json_shaped:
            return {}                      # failed JSON must never fall back to form parsing
        try:
            pairs = parse_qsl(raw.decode('utf-8', 'replace'), keep_blank_values=True,
                              max_num_fields=BACK_MAX_FIELDS)
        except ValueError:
            return {}
        return _flat(dict(pairs))

    head = raw.decode('utf-8', 'replace').lstrip('\ufeff \t\r\n')[:1]
    json_shaped = 'json' in ctype or head in ('{', '[')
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
    label = _ctype_label(content_type)
    lowered = {str(n).strip().lower() for n in fields}
    if not (lowered & _RECOGNISED_LOG_FIELDS):
        return '[unparsed/unrecognised, %d bytes, %s]' % (len(raw), label)
    parts = []
    for name, value in fields.items():
        key = str(name).strip().lower()
        if key in _KNOWN_FIELDS and _SAFE_NAME.fullmatch(str(name).strip()):
            parts.append('%s=%s' % (_KNOWN_FIELDS[key], _safe_value(key, value)))
        else:
            parts.append('<field>=***')          # unknown / odd / data-like name
    text = '&'.join(parts)
    text = '[%s, %d bytes, %d fields, %s] %s' % (outcome, len(raw), len(fields), label, text)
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
        except (ValueError, RecursionError):
            return {}
        return _flat(data) if isinstance(data, dict) else {}

    for parse in ((as_json, as_form) if 'json' in ctype else (as_form, as_json)):
        try:
            fields = parse()
        except Exception:                 # defensive: hostile input must never become a 500
            fields = {}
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
    try:
        logger.info('Oceanpayment back body (allowlisted fields only, content-type %r): %s',
                    _ctype_label(request.META.get('CONTENT_TYPE')),
                    sanitize_raw_body(raw, request.META.get('CONTENT_TYPE')))
    except Exception:
        logger.warning('Oceanpayment back body could not be summarised for the log')
    try:
        fields = parse_back_body(raw, request.META.get('CONTENT_TYPE'))
    except Exception:
        fields = {}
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
