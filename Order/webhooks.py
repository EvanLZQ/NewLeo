"""PayPal webhook: server-to-server settlement of captured payments.

This is the safety net for "the customer paid but their browser never told us"
(closed tab, dropped connection, expired guest session). It is OFF unless
PAYPAL_WEBHOOK_ID is set, and every request must pass PayPal's own
verify-webhook-signature call before anything is read from it.

Dashboard setup (Edward): developer.paypal.com -> app -> Webhooks -> add
https://admin.eyelovewear.com/api/order/paypal_webhook subscribed to
"Payment capture completed", then put the webhook's id in PAYPAL_WEBHOOK_ID.

Only PAYMENT.CAPTURE.COMPLETED is acted on, and only for payments bound to our
order number (custom_id/invoice_id): the webhook has no session to prove who is
asking, so unbound payments are left to staff / reconcile_paypal_orders.

Settlement is the shared payments.settle_order_payment: an exact USD payment
marks the order PAID; a verified capture with the wrong amount/currency, a
duplicate capture, or an exhausted coupon is recorded and sent to staff review
(acknowledged, never auto-fulfilled and never dropped).
"""
import json
import logging

import requests
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import payments
from .models import OrderInfo

logger = logging.getLogger(__name__)

_SIGNATURE_HEADERS = {
    'auth_algo': 'HTTP_PAYPAL_AUTH_ALGO',
    'cert_url': 'HTTP_PAYPAL_CERT_URL',
    'transmission_id': 'HTTP_PAYPAL_TRANSMISSION_ID',
    'transmission_sig': 'HTTP_PAYPAL_TRANSMISSION_SIG',
    'transmission_time': 'HTTP_PAYPAL_TRANSMISSION_TIME',
}


def verify_webhook_signature(request, event):
    """True/False from PayPal's verify-webhook-signature API; None when PayPal
    could not be asked (caller answers 503 so PayPal retries)."""
    payload = {key: request.META.get(meta, '') for key, meta in _SIGNATURE_HEADERS.items()}
    if not all(payload.values()):
        return False
    payload['webhook_id'] = settings.PAYPAL_WEBHOOK_ID
    payload['webhook_event'] = event
    try:
        token = payments._get_paypal_access_token()
        resp = requests.post(
            f'{payments.PAYPAL_API_BASE}/v1/notifications/verify-webhook-signature',
            json=payload, headers={'Authorization': f'Bearer {token}'}, timeout=10)
        resp.raise_for_status()
        return resp.json().get('verification_status') == 'SUCCESS'
    except Exception:
        logger.exception('Could not verify PayPal webhook signature')
        return None


@csrf_exempt
@require_POST
def paypal_webhook(request):
    if not settings.PAYPAL_WEBHOOK_ID:
        # Disabled until configured: indistinguishable from a missing route.
        return HttpResponse(status=404)
    try:
        event = json.loads(request.body.decode('utf-8'))
        if not isinstance(event, dict):
            raise ValueError('event is not an object')
    except (ValueError, UnicodeDecodeError):
        return HttpResponse(status=400)

    verified = verify_webhook_signature(request, event)
    if verified is None:
        return HttpResponse(status=503)
    if not verified:
        logger.warning('Rejected PayPal webhook with an invalid signature')
        return HttpResponse(status=400)

    if event.get('event_type') != 'PAYMENT.CAPTURE.COMPLETED':
        return JsonResponse({'ignored': event.get('event_type')})

    def _obj(value):
        return value if isinstance(value, dict) else {}

    resource = _obj(event.get('resource'))
    order_number = resource.get('custom_id') or resource.get('invoice_id') or ''
    paypal_order_id = _obj(_obj(resource.get('supplementary_data'))
                           .get('related_ids')).get('order_id') or ''
    capture_id = resource.get('id')
    if not isinstance(capture_id, str) or not capture_id:
        capture_id = None
    def alert(reason):
        """True when staff were notified; False -> the caller answers 503 so PayPal redelivers
        (an unmatched payment must never be acknowledged without anyone being told)."""
        return payments.alert_unmatched_payment_event(
            event.get('id'), paypal_order_id, capture_id, order_number, reason)

    if (not isinstance(order_number, str) or not isinstance(paypal_order_id, str)
            or not order_number or not paypal_order_id):
        logger.warning('PayPal capture webhook %s has no order binding', event.get('id'))
        if not alert('no order reference / PayPal order id on the verified event (unbound)'):
            return HttpResponse(status=503)
        return JsonResponse({'ignored': 'unbound'})

    order = OrderInfo.objects.filter(order_number=order_number).order_by('-id').first()
    if order is None:
        logger.error('PayPal capture webhook for unknown order number %s', order_number)
        if not alert('no local order has this order number (unknown order)'):
            return HttpResponse(status=503)
        return JsonResponse({'ignored': 'unknown_order'})

    result = payments.settle_order_payment(
        {'pk': order.pk}, paypal_order_id,
        payment_response={'webhook_event_id': event.get('id')},
        require_binding=True, source='webhook', capture_id=capture_id)
    if result.outcome == 'paid':
        payments.finalize_paid_order(result.order)
    if (capture_id and result.outcome in ('paid', 'review', 'duplicate', 'already_paid')
            and not payments.capture_accounted(paypal_order_id, capture_id)):
        # Another capture of the same PayPal order was settled, but THIS signed event's own
        # capture is not recorded (PayPal's lookup does not list it yet): never acknowledge it
        # unrecorded. The retry takes the additional-capture path.
        logger.warning('PayPal capture webhook %s: capture %s of PayPal order %s not recorded yet; '
                       'asking PayPal to retry', event.get('id'), capture_id, paypal_order_id)
        return HttpResponse(status=503)
    if result.outcome == 'rejected' and result.retryable:
        return HttpResponse(status=503)   # PayPal will retry later
    elif result.outcome in ('review', 'duplicate'):
        # Verified money that is not a normal paid order (wrong amount /
        # currency, coupon used up, duplicate capture, ...): recorded and
        # flagged for staff by settle_order_payment; acknowledge so PayPal stops.
        logger.error('PayPal capture webhook %s for order %s (PayPal order %s) -> %s',
                     event.get('id'), order_number, paypal_order_id, result.outcome)
    elif result.outcome == 'rejected':
        # A signed capture event that cannot be attached to this order (wrong
        # merchant/binding/amount shape, already used, ...): keep identifiers so
        # staff can investigate; acknowledge (retrying cannot change the answer).
        logger.error(
            'PayPal capture webhook %s could not be attributed: order %s, PayPal order %s: %s',
            event.get('id'), order_number, paypal_order_id, (result.body or {}).get('error'))
        if not alert('permanent rejection: %s' % (result.body or {}).get('error')):
            return HttpResponse(status=503)
    return JsonResponse({'outcome': result.outcome})
