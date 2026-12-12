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

    resource = event.get('resource') or {}
    order_number = resource.get('custom_id') or resource.get('invoice_id') or ''
    paypal_order_id = (((resource.get('supplementary_data') or {})
                        .get('related_ids') or {}).get('order_id') or '')
    if not order_number or not paypal_order_id:
        logger.warning('PayPal capture webhook %s has no order binding; leaving it to '
                       'reconcile_paypal_orders', event.get('id'))
        return JsonResponse({'ignored': 'unbound'})

    order = OrderInfo.objects.filter(order_number=order_number).order_by('-id').first()
    if order is None:
        logger.error('PayPal capture webhook for unknown order number %s', order_number)
        return JsonResponse({'ignored': 'unknown_order'})

    result = payments.settle_order_payment(
        {'pk': order.pk}, paypal_order_id,
        payment_response={'webhook_event_id': event.get('id')},
        require_binding=True, source='webhook')
    if result.outcome == 'paid':
        payments.finalize_paid_order(result.order)
    elif result.outcome == 'rejected' and result.retryable:
        return HttpResponse(status=503)   # PayPal will retry later
    return JsonResponse({'outcome': result.outcome})
