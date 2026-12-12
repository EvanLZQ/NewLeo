"""Find PayPal payments that were captured but never confirmed on our side.

    python manage.py reconcile_paypal_orders                 # report only (default)
    python manage.py reconcile_paypal_orders --apply         # also settle what is safe
    python manage.py reconcile_paypal_orders --hours 168

Looks at recent orders that are not PAID and have a PayPal order id recorded
(POST attach_paypal_order, written by the checkout before it takes payment),
asks PayPal for each one, and classifies it:

  CAPTURED-UNPAID   PayPal has the money, our order is not PAID  -> --apply settles it
                    (same rules as the browser confirm: capture COMPLETED, amount >= total,
                    PayPal order bound to OUR order number; if the order cannot be shipped
                    as-is it is flagged needs_review instead of silently lost)
  CAPTURED-UNBOUND  captured, but the PayPal order carries no order number -> manual
  CAPTURE-PENDING   PayPal capture is PENDING (not money yet) -> try again later
  NEEDS-REVIEW      already parked for staff (needs_review) -> list only
  not captured      buyer never approved / abandoned -> counted, not listed
  LOOKUP-FAILED     could not reach PayPal -> try again

Nothing is changed without --apply. Safe to run repeatedly (idempotent).

Scheduling (NOT installed by this change). On the server, e.g. every 15 minutes:
    */15 * * * * cd /path/to/NewLeo && docker-compose exec -T eyeloveware \
        python manage.py reconcile_paypal_orders --apply >> /var/log/elw-reconcile.log 2>&1
Run it dry first (no --apply) for a few days and read the output.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from Order import payments
from Order.models import OrderInfo


class Command(BaseCommand):
    help = 'Report (and with --apply, repair) PayPal payments captured but not confirmed.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Settle captured-but-unpaid orders (default: report only).')
        parser.add_argument('--hours', type=int, default=72,
                            help='Look back this many hours (default 72).')
        parser.add_argument('--limit', type=int, default=500,
                            help='Maximum orders to check (default 500).')

    def handle(self, *args, **opts):
        since = timezone.now() - timedelta(hours=opts['hours'])
        apply = opts['apply']
        orders = (OrderInfo.objects
                  .exclude(payment_status='PAID')
                  .exclude(paypal_order_id='')
                  .filter(created_at__gte=since)
                  .order_by('created_at')[:opts['limit']])
        counts = {}

        def note(kind, order, extra=''):
            counts[kind] = counts.get(kind, 0) + 1
            if kind != 'not captured':
                self.stdout.write('%-17s %s (id %s) PayPal %s %s' % (
                    kind, order.order_number, order.pk, order.paypal_order_id, extra))

        for order in orders:
            if order.needs_review:
                note('NEEDS-REVIEW', order, order.review_note)
                continue
            paypal_order = payments._fetch_paypal_order(order.paypal_order_id)
            if paypal_order is None:
                note('LOOKUP-FAILED', order)
                continue
            check = payments.inspect_paypal_order(
                paypal_order, order.total_amount, order.order_number, require_binding=True)
            if check.ok:
                if not apply:
                    note('CAPTURED-UNPAID', order, '(dry run: would settle)')
                    continue
                result = payments.settle_order_payment(
                    {'pk': order.pk}, order.paypal_order_id,
                    payment_response={'reconcile': True},
                    require_binding=True, source='reconcile')
                if result.outcome == 'paid':
                    payments.finalize_paid_order(result.order)
                note('CAPTURED-UNPAID', order, '-> %s' % result.outcome)
            elif check.capture_pending:
                note('CAPTURE-PENDING', order, check.error)
            elif check.error == 'PayPal payment is not linked to this order' \
                    and paypal_order.get('status') == 'COMPLETED':
                note('CAPTURED-UNBOUND', order, '(pre-binding checkout; settle by hand)')
            elif paypal_order.get('status') == 'COMPLETED':
                # Captured but wrong amount / wrong order / wrong merchant.
                note('CAPTURED-MISMATCH', order, check.error)
            else:
                note('not captured', order)

        summary = ', '.join('%s=%d' % kv for kv in sorted(counts.items())) or 'nothing to check'
        self.stdout.write('%s: %s' % ('APPLIED' if apply else 'DRY RUN', summary))
