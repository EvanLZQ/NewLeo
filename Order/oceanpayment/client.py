"""Oceanpayment order-status query API (/service/check/normal). Read-only: it never changes
anything at Oceanpayment. The response signature is verified before anything is trusted.

Never logs or returns the secure code, the request signature or the raw response body."""
import logging

import requests
from django.conf import settings

from . import config, signatures
from .xml_parser import MAX_BYTES, XmlRejected, parse_flat_xml

logger = logging.getLogger(__name__)


class QueryError(Exception):
    """The query could not be completed or its answer cannot be trusted (transient)."""


def _bounded_body(resp):
    """The response body, read incrementally and refused once it exceeds MAX_BYTES (so a huge
    answer is never buffered whole). Falls back to ``.content`` for objects without a stream."""
    if hasattr(resp, 'iter_content'):
        chunks, total = [], 0
        try:
            for chunk in resp.iter_content(chunk_size=8192):
                total += len(chunk)
                if total > MAX_BYTES:
                    raise QueryError('response too large')
                chunks.append(chunk)
        except requests.RequestException as exc:
            raise QueryError('read failed: %s' % type(exc).__name__)
        finally:
            close = getattr(resp, 'close', None)
            if close:
                close()
        return b''.join(chunks)
    return resp.content if len(resp.content) <= MAX_BYTES else b''


def query_order(order_number, *, post=None):
    """Ask Oceanpayment about ``order_number``. Returns the verified response fields (a dict:
    order_number, order_currency, order_amount, payment_id, payment_results, auth_status, ...).
    Raises QueryError on network errors, HTTP errors, malformed XML or a bad signature.
    ``post`` is an injectable ``requests.post`` replacement (tests)."""
    post = post or requests.post
    secure = config.secure_code()
    form = {'account': config.account(), 'terminal': config.terminal(),
            'order_number': order_number}
    form['signValue'] = signatures.sign_query(form, secure)
    try:
        resp = post(config.query_url(), data=form, timeout=getattr(
            settings, 'OCEANPAYMENT_QUERY_TIMEOUT', 10), allow_redirects=False,
            stream=True)
    except requests.RequestException as exc:
        raise QueryError('request failed: %s' % type(exc).__name__)
    if resp.status_code != 200:
        raise QueryError('http %s' % resp.status_code)
    try:
        _root, fields = parse_flat_xml(_bounded_body(resp), root='response',
                                       container='paymentInfo', allow_nested=True)
    except XmlRejected as exc:
        raise QueryError('unusable response: %s' % exc)
    if not signatures.verify_query_response(fields, secure):
        raise QueryError('response signature mismatch')
    if fields.get('account') != config.account() or fields.get('terminal') != config.terminal():
        raise QueryError('response for another account/terminal')
    if fields.get('order_number') != order_number:
        raise QueryError('response for another order')
    return fields
