"""Oceanpayment SHA-256 signatures (pure functions, no Django, no I/O).

Formulas (docs: zh_payment_sign.md, zh_webhook_payments_checkout.md, zh_compliance-and-security_sign_orders.md);
every structure is "fields concatenated in this exact order + secureCode", SHA-256, hex:

* embedded request   : account terminal order_number order_currency order_amount
                       billing_firstName billing_lastName billing_email
* result (browser ``backUrl`` POST, SDK realtime result AND the ``noticeUrl`` webhook, type
  ``transaction``): account terminal order_number order_currency order_amount order_notes
                       card_number payment_id payment_authType payment_status payment_details
                       payment_risk
* order status query request  : account terminal order_number
* order status query response : account terminal order_number order_currency order_amount
                       order_sourceUrl payment_id payment_results payment_dateTime auth_status

Empty fields count as empty strings (the vendor samples concatenate every field).

Normalisation (vendor ``OceanHtmlSpecialChars``): trim, then replace each of ``< > ' "`` with ONE
space. That single pass is NOT idempotent (``"x"`` -> `` x ``, which the vendor trims to ``x``
when it re-normalises what we sent). Outbound values therefore use ``canonical()`` (the fixed
point: trim, replace, trim): the sent value, the signed value and the vendor's own normalisation
of the sent value are all the same string. ``normalize()`` stays the exact single vendor pass and
is only used to verify messages that Oceanpayment signed.
"""
import hashlib
import hmac
import re

REQUEST_FIELDS = (
    'account', 'terminal', 'order_number', 'order_currency', 'order_amount',
    'billing_firstName', 'billing_lastName', 'billing_email')
RESULT_FIELDS = (
    'account', 'terminal', 'order_number', 'order_currency', 'order_amount', 'order_notes',
    'card_number', 'payment_id', 'payment_authType', 'payment_status', 'payment_details',
    'payment_risk')
QUERY_REQUEST_FIELDS = ('account', 'terminal', 'order_number')
QUERY_RESPONSE_FIELDS = (
    'account', 'terminal', 'order_number', 'order_currency', 'order_amount', 'order_sourceUrl',
    'payment_id', 'payment_results', 'payment_dateTime', 'auth_status')

# PHP trim() default character list
_TRIM = ' \t\n\r\0\x0b'
_REPLACE = str.maketrans({'<': ' ', '>': ' ', "'": ' ', '"': ' '})
_HEX64 = re.compile(r'^[0-9a-fA-F]{64}$')


def normalize(value):
    """The vendor's single pass: trim, then replace < > ' " with a single space each.
    None -> ''. (Not idempotent: see ``canonical``.)"""
    if value is None:
        return ''
    return str(value).strip(_TRIM).translate(_REPLACE)


def canonical(value):
    """Idempotent form for OUTBOUND values: ``canonical(canonical(x)) == canonical(x)`` and the
    vendor's ``normalize`` leaves it unchanged, so what we sign is exactly what is sent."""
    return normalize(value).strip(_TRIM)


def normalize_fields(fields):
    """A copy of ``fields`` with every value canonicalised (use for BOTH signing and sending)."""
    return {k: canonical(v) for k, v in fields.items()}


def _digest(parts, secure_code):
    text = ''.join(parts) + (secure_code or '')
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def sign(field_names, values, secure_code, *, normalized=True, normalizer=None):
    """Hex SHA-256 over ``values[name]`` for ``field_names`` (missing = '') + secure code."""
    norm = normalizer or normalize
    parts = [(norm(values.get(n)) if normalized else str(values.get(n) or ''))
             for n in field_names]
    return _digest(parts, secure_code)


def sign_request(values, secure_code):
    """signValue for the embedded checkout. ``values`` should already be canonical (the same
    dict that is sent); canonicalising again changes nothing."""
    return sign(REQUEST_FIELDS, values, secure_code, normalizer=canonical)


def sign_query(values, secure_code):
    return sign(QUERY_REQUEST_FIELDS, values, secure_code)


def signatures_equal(local, received):
    """Constant-time, case-insensitive hex comparison with a strict length/format check."""
    if not isinstance(local, str) or not isinstance(received, str):
        return False
    received = received.strip()
    if not (_HEX64.match(local) and _HEX64.match(received)):
        return False
    return hmac.compare_digest(local.lower().encode('ascii'), received.lower().encode('ascii'))


def verify(field_names, values, secure_code, received_sign):
    """True when ``received_sign`` matches the signature of ``values``.

    The vendor signs normalised values; the first candidate is therefore the normalised
    concatenation. A raw (un-normalised) concatenation is accepted as a second candidate,
    because a field such as ``payment_details`` is relayed by the vendor as received. Either
    way the secure code is part of the hash, so this widens nothing for an attacker."""
    if not secure_code:
        return False
    candidates = {sign(field_names, values, secure_code, normalized=True),
                  sign(field_names, values, secure_code, normalized=False)}
    ok = False
    for candidate in candidates:    # no early exit: constant work
        ok |= signatures_equal(candidate, received_sign)
    return ok


def verify_result(values, secure_code):
    """Verify a browser back-POST / SDK result / webhook transaction notice."""
    return verify(RESULT_FIELDS, values, secure_code, values.get('signValue'))


def verify_query_response(values, secure_code):
    return verify(QUERY_RESPONSE_FIELDS, values, secure_code, values.get('signValue'))
