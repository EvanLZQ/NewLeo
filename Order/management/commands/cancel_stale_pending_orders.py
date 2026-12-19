"""Cancel abandoned checkout attempts (UNPAID orders nobody paid for).

    python manage.py cancel_stale_pending_orders                  # report only (default)
    python manage.py cancel_stale_pending_orders --apply          # cancel what provably never started paying
    python manage.py cancel_stale_pending_orders --minutes 120 --apply

A pending order is created when a customer reaches the payment step. If they
leave, it stays PROCESSING + UNPAID. This command cancels the ones older than
--minutes (default 30, also the minimum), using the same code the checkout itself uses
(Order.views._cancel_orders): the items go back to the cart and the order is
marked CANCELED; nothing is deleted.

An order is cancelled ONLY when it provably never entered a payment attempt
(Order.payments.cancellation_block_reason). Everything else is left alone and
reported with the reason:

  ATTEMPT_STARTED   a payment attempt was registered (begin_paypal_attempt) but no
                    PayPal id is known: PayPal may hold an order we cannot see
  ATTACHED          a verified PayPal order id is on record
  PAYMENT_RECORDED  a payment is recorded for it
  REVIEW            flagged needs_review
  LEGACY            created before / outside the attempt protocol (cannot prove that
                    PayPal was never opened)

No flag and no PayPal answer (CREATED, SAVED, unreachable, ...) can make a
protected order cancellable here; ``--include-unverified`` is accepted only so
old cron lines keep running and has NO effect. Releasing a protected order is a
staff decision made after checking PayPal (admin), not a cleanup option.

Protected attempts older than PAYPAL_ATTEMPT_ESCALATE_HOURS are listed as
ESCALATE (still protected); reconcile_paypal_orders flags them for staff.

Safe to run repeatedly. Cron (NOT installed by this change), every 30 minutes:
    */30 * * * * cd /path/to/NewLeo && docker-compose exec -T eyeloveware \
        python manage.py cancel_stale_pending_orders --apply >> /var/log/elw-stale.log 2>&1
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from Order import payments
from Order.models import OrderInfo
from Order.views import _cancel_orders


class Command(BaseCommand):
    help = 'Cancel old UNPAID pending orders that never started a PayPal payment attempt.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Actually cancel (default: report only).')
        parser.add_argument('--minutes', type=int, default=30,
                            help='Only orders older than this (default 30, minimum 30).')
        parser.add_argument('--include-unverified', action='store_true',
                            help='Deprecated, no effect: protected orders are never cancelled here.')
        parser.add_argument('--limit', type=int, default=500,
                            help='Orders per batch (default 500); the run continues until all are seen.')

    def handle(self, *args, **opts):
        minutes = max(30, opts['minutes'])
        now = timezone.now()
        cutoff = now - timedelta(minutes=minutes)
        escalate_before = now - timedelta(hours=settings.PAYPAL_ATTEMPT_ESCALATE_HOURS)
        apply = opts['apply']
        if opts['include_unverified']:
            self.stdout.write('NOTE: --include-unverified is ignored (protected orders are never cancelled).')
        limit = max(1, opts['limit'])

        def candidates():
            """Every candidate, oldest id first, one batch per query keyed on the
            last id seen: protected orders stay eligible forever, so a plain
            "first N" would never reach the actionable ones behind them."""
            last = 0
            while True:
                batch = list(OrderInfo.objects
                             .filter(payment_status='UNPAID', created_at__lt=cutoff, pk__gt=last)
                             .exclude(order_status='CANCELED')
                             .order_by('pk')[:limit])
                yield from batch
                if len(batch) < limit:
                    return
                last = batch[-1].pk

        counts = {}

        def note(kind, order, extra=''):
            counts[kind] = counts.get(kind, 0) + 1
            self.stdout.write('%-17s %s (id %s, %s) %s' % (
                kind, order.order_number, order.pk,
                order.created_at.strftime('%Y-%m-%d %H:%M'), extra))

        for order in candidates():
            reason = payments.cancellation_block_reason(order)
            if reason:
                note('KEPT-' + reason, order)
                started = order.paypal_attempt_started_at or order.created_at
                if reason in ('ATTEMPT_STARTED', 'ATTACHED') and started < escalate_before:
                    note('ESCALATE', order, '(unresolved payment attempt > %dh; still protected)'
                         % settings.PAYPAL_ATTEMPT_ESCALATE_HOURS)
                continue
            if not apply:
                note('WOULD-CANCEL', order)
                continue
            # Same shared policy, re-judged under the row lock.
            held = _cancel_orders(OrderInfo.objects.filter(pk=order.pk))
            note('KEPT' if held else 'CANCELED', order)

        summary = ', '.join('%s=%d' % kv for kv in sorted(counts.items())) or 'nothing to do'
        self.stdout.write('%s: %s' % ('APPLIED' if apply else 'DRY RUN', summary))
