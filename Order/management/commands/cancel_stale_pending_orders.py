"""Cancel abandoned checkout attempts (UNPAID orders nobody paid for).

    python manage.py cancel_stale_pending_orders                  # report only (default)
    python manage.py cancel_stale_pending_orders --apply          # cancel what is provably unpaid
    python manage.py cancel_stale_pending_orders --minutes 120 --apply

A pending order is created when a customer reaches the payment step. If they
leave, it stays PROCESSING + UNPAID (it was only cleaned up when the same
customer started another checkout). This command cancels the ones older than
--minutes (default 30, also the minimum), using the same code the checkout itself uses
(Order.views._cancel_orders): the items go back to the cart and the order is
marked CANCELED; nothing is deleted.

An order is cancelled ONLY when it is provably unpaid:
  * no payment is recorded for it, and
  * PayPal answers and says the PayPal order we saved for it was never
    approved/captured. If PayPal cannot be reached, the order is skipped.
Orders with no PayPal order id on record (every checkout made before the
payment-binding release) cannot be checked against PayPal. They are listed as
UNVERIFIABLE and left alone, unless you pass --include-unverified after
checking PayPal's activity yourself.

Orders flagged needs_review, or with a payment recorded, are never touched.
Safe to run repeatedly. Cron (NOT installed by this change), every 30 minutes:
    */30 * * * * cd /path/to/NewLeo && docker-compose exec -T eyeloveware \
        python manage.py cancel_stale_pending_orders --apply >> /var/log/elw-stale.log 2>&1
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from Order import payments
from Order.models import OrderInfo
from Order.views import _cancel_orders


class Command(BaseCommand):
    help = 'Cancel old UNPAID pending orders after confirming PayPal has no capture.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Actually cancel (default: report only).')
        parser.add_argument('--minutes', type=int, default=30,
                            help='Only orders older than this (default 30, minimum 30).')
        parser.add_argument('--include-unverified', action='store_true',
                            help='Also cancel orders that have no PayPal order id on record '
                                 '(PayPal cannot be asked about them).')
        parser.add_argument('--limit', type=int, default=500)

    def handle(self, *args, **opts):
        minutes = max(30, opts['minutes'])
        cutoff = timezone.now() - timedelta(minutes=minutes)
        apply = opts['apply']
        candidates = (OrderInfo.objects
                      .filter(payment_status='UNPAID', created_at__lt=cutoff, needs_review=False)
                      .exclude(order_status='CANCELED')
                      .order_by('created_at')[:opts['limit']])
        counts = {}

        def note(kind, order, extra=''):
            counts[kind] = counts.get(kind, 0) + 1
            self.stdout.write('%-12s %s (id %s, %s) %s' % (
                kind, order.order_number, order.pk,
                order.created_at.strftime('%Y-%m-%d %H:%M'), extra))

        for order in candidates:
            if not order.paypal_order_id and not opts['include_unverified']:
                note('UNVERIFIABLE', order, '(no PayPal order id on record; check PayPal by hand)')
                continue
            if payments.payment_in_flight(order):
                # Recorded payment, PayPal says approved/captured, or PayPal unreachable.
                note('KEPT', order, '(payment may be real or PayPal not reachable)')
                continue
            if not apply:
                note('WOULD-CANCEL', order)
                continue
            held = _cancel_orders(OrderInfo.objects.filter(pk=order.pk))
            note('KEPT' if held else 'CANCELED', order)

        summary = ', '.join('%s=%d' % kv for kv in sorted(counts.items())) or 'nothing to do'
        self.stdout.write('%s: %s' % ('APPLIED' if apply else 'DRY RUN', summary))
