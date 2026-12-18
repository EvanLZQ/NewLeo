"""Find PayPal payments that were captured but never confirmed on our side, and
unresolved payment attempts that need a human.

    python manage.py reconcile_paypal_orders                 # report only (default)
    python manage.py reconcile_paypal_orders --apply         # also settle / flag what is safe
    python manage.py reconcile_paypal_orders --hours 168
    python manage.py reconcile_paypal_orders --after-id 1234 # continue a previous batch

Looks at (a) recent orders that are not PAID and have a PayPal order id on
record, PLUS every order with a registered payment attempt however old (the
72 hour lookback must never let an unresolved attempt age out unnoticed), and
(b) attempts that never got a PayPal id. Asks PayPal about (a) and classifies:

  CAPTURED-UNPAID     PayPal has the exact USD amount for OUR order, order not PAID
                      -> --apply settles it (same rules as the browser confirm and webhook)
  CAPTURED-MISMATCH   captured and attributable to the order but the amount / currency /
                      captures are wrong, or captured for another order/merchant ->
                      --apply records the attributable ones and flags needs_review (staff
                      refund/ship by hand); never auto-fulfilled, never dropped
  CAPTURED-UNBOUND    captured, but the PayPal order carries no order number -> manual
  CAPTURE-PENDING     PayPal capture is PENDING (not money yet) -> try again later
  ATTACHED-UNRESOLVED PayPal order attached, not captured, older than
                      PAYPAL_ATTEMPT_ALERT_MINUTES (30) -> listed, still protected
  ATTEMPT-NO-ID       attempt registered but no PayPal id after
                      PAYPAL_ATTEMPT_ALERT_MINUTES (30): PayPal may hold an order we
                      cannot see -> investigate by hand in PayPal
  ESCALATED-24H       unresolved attempt (with or without id) older than
                      PAYPAL_ATTEMPT_ESCALATE_HOURS (24) -> --apply flags needs_review
                      once (also when PayPal lookups fail or the capture stays pending)
                      and e-mails staff (an "unresolved" mail, not a captured-payment
                      one); the order STAYS protected and is not reported as paid
  EXTRA-CAPTURE       order already PAID but PayPal lists another completed capture we never
                      recorded (paid within --paid-hours) -> --apply records it and flags
                      needs_review (duplicate payment) once
  NEEDS-REVIEW        payment recorded and parked for staff -> list only (an order flagged
                      only as an unresolved attempt is still checked against PayPal and
                      settled if a capture shows up)
  LOOKUP-FAILED       could not reach PayPal -> try again
  not captured        buyer never approved / abandoned (young) -> counted, not listed

Nothing is changed without --apply. Safe to run repeatedly (idempotent).
Batches: --limit orders per query (oldest id first). Each scan keeps going batch
after batch until the table is exhausted, so one scheduled run covers everything
and old protected orders cannot starve newer ones. --after-id only starts the
scan later (manual use).

Scheduling (NOT installed by this change). Every 15 minutes:
    */15 * * * * cd /path/to/NewLeo && docker-compose exec -T eyeloveware \
        python manage.py reconcile_paypal_orders --apply >> /var/log/elw-reconcile.log 2>&1
Run it dry first (no --apply) for a few days and read the output.
"""
import argparse
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from Order import payments
from Order.models import OrderInfo, OrderPayment


def _positive_int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError('%r is not an integer' % (value,))
    if number < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return number


class Command(BaseCommand):
    help = 'Report (and with --apply, repair) PayPal payments captured but not confirmed.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Settle captured-but-unpaid orders and flag escalations (default: report only).')
        parser.add_argument('--hours', type=int, default=72,
                            help='Look back this many hours for ordinary orders (default 72).')
        parser.add_argument('--limit', type=_positive_int, default=500,
                            help='Orders per batch, at least 1 (default 500); scans continue '
                                 'until exhausted.')
        parser.add_argument('--after-id', type=int, default=0,
                            help='Start the scan after this order id (manual use; a scheduled '
                                 'run needs no cursor).')
        parser.add_argument('--paid-hours', type=int, default=24,
                            help='Also re-check orders paid within this many hours for '
                                 'additional captures (default 24; 0 disables).')

    def handle(self, *args, **opts):
        now = timezone.now()
        since = now - timedelta(hours=opts['hours'])
        alert_after = timedelta(minutes=settings.PAYPAL_ATTEMPT_ALERT_MINUTES)
        escalate_after = timedelta(hours=settings.PAYPAL_ATTEMPT_ESCALATE_HOURS)
        apply = opts['apply']
        limit = opts['limit']
        cursor = opts['after_id']
        counts = {}

        def note(kind, order, extra=''):
            counts[kind] = counts.get(kind, 0) + 1
            if kind != 'not captured':
                self.stdout.write('%-19s %s (id %s) PayPal %s %s' % (
                    kind, order.order_number, order.pk, order.paypal_order_id or '-', extra))

        def age_of(order):
            return now - (order.paypal_attempt_started_at or order.created_at)

        def scan(make_queryset):
            """Every matching order, oldest id first, ``limit`` at a time. A
            fresh query per batch keyed on the last id seen, so the scheduled
            (cursor-less) run walks the WHOLE table and a pile of old protected
            orders can never starve newer ones."""
            last = cursor
            while True:
                batch = list(make_queryset().filter(pk__gt=last).order_by('pk')[:limit])
                yield from batch
                if len(batch) < limit:
                    return
                last = batch[-1].pk

        def escalation_due(order):
            return age_of(order) >= escalate_after and (
                order.paypal_attempt_id or order.paypal_checkout_version is None)

        def escalate(order, why):
            """Flag an unresolved attempt for staff once (the order stays
            protected). NOT a payment: no OrderPayment, the customer is never told
            money was received, and staff get the "unresolved" mail, not the
            "captured payment" one."""
            if order.needs_review:
                return      # already with staff
            note('ESCALATED-24H', order, '(%s, %dh old)' % (why, age_of(order).total_seconds() // 3600))
            if apply:
                text = ('PayPal payment attempt unresolved for more than %dh (%s)'
                        % (settings.PAYPAL_ATTEMPT_ESCALATE_HOURS, why))
                flagged = OrderInfo.objects.filter(
                    pk=order.pk, needs_review=False, payment_status='UNPAID').update(
                    needs_review=True,
                    review_note='[unresolved_attempt] %s; check PayPal before releasing.' % text)
                if flagged:
                    payments._alert_unresolved(order, text)

        def record_extra_captures(order, why):
            """Record completed captures PayPal lists that we hold no payment for yet."""
            for provider_id in payments.provider_order_ids(order):
                extra_ids = payments.unrecorded_completed_captures(
                    order, paypal_order_id=provider_id)
                if extra_ids is None:
                    note('LOOKUP-FAILED', order, '(%s, PayPal order %s)' % (why, provider_id))
                    continue
                for capture_id in extra_ids:
                    if not apply:
                        note('EXTRA-CAPTURE', order,
                             '%s of %s (dry run: would record and flag)' % (capture_id, provider_id))
                        continue
                    result = payments.settle_order_payment(
                        {'pk': order.pk}, provider_id,
                        payment_response={'reconcile': True},
                        require_binding=True, source='reconcile', capture_id=capture_id)
                    note('EXTRA-CAPTURE', order,
                         '%s of %s -> %s' % (capture_id, provider_id, result.outcome))

        # (a) orders with a PayPal id: recent ones, plus every registered attempt.
        def with_id_qs():
            return (OrderInfo.objects
                    .exclude(payment_status='PAID')
                    .exclude(paypal_order_id='')
                    .filter(Q(created_at__gte=since) | Q(paypal_attempt_id__isnull=False)
                            # legacy (pre-attempt) attached orders never age out either
                            | (Q(paypal_checkout_version__isnull=True)
                               & ~Q(order_status='CANCELED'))))

        for order in scan(with_id_qs):
            if order.needs_review and payments.has_payment_evidence(order):
                note('NEEDS-REVIEW', order, order.review_note)
                # Already with staff, but a further capture PayPal lists must still be recorded.
                record_extra_captures(order, 'review order re-check')
                continue
            # (An order escalated only for being unresolved has NO payment
            # evidence: keep asking PayPal, it may capture later.)
            paypal_order = payments._fetch_paypal_order(order.paypal_order_id)
            if paypal_order is None:
                note('LOOKUP-FAILED', order)
                if escalation_due(order):
                    escalate(order, 'PayPal order could not be looked up')
                continue
            check = payments.inspect_paypal_order(
                paypal_order, order.total_amount, order.order_number, require_binding=True,
                paypal_order_id=order.paypal_order_id,
                strict=order.paypal_checkout_version == payments.CHECKOUT_VERSION)
            if check.ok or check.mismatch:
                kind = 'CAPTURED-UNPAID' if check.ok else 'CAPTURED-MISMATCH'
                if not apply:
                    note(kind, order, '(dry run: would settle)' if check.ok
                         else '(dry run: would record and flag) ' + check.error)
                    continue
                result = payments.settle_order_payment(
                    {'pk': order.pk}, order.paypal_order_id,
                    payment_response={'reconcile': True},
                    require_binding=True, source='reconcile')
                if result.outcome == 'paid':
                    payments.finalize_paid_order(result.order)
                note(kind, order, '-> %s' % result.outcome)
                if result.outcome == 'rejected' and escalation_due(order):
                    # PayPal shows a capture but it could not be settled (e.g. the
                    # settlement lookup failed): do not let it stay silent.
                    escalate(order, 'PayPal capture found but could not be settled')
            elif check.capture_pending:
                note('CAPTURE-PENDING', order, check.error)
                if escalation_due(order):
                    escalate(order, 'PayPal capture still pending')
            elif check.terminal:
                note('PAYPAL-TERMINAL', order, check.error)
                if escalation_due(order):
                    escalate(order, check.error)
            elif check.bound and paypal_order.get('status') == 'COMPLETED':
                # Ours, but PayPal reports a capture state we do not recognise: staff look.
                note('CAPTURE-UNRECOGNISED', order, check.error)
                if escalation_due(order):
                    escalate(order, check.error)
            elif check.error == 'PayPal payment is not linked to this order' \
                    and paypal_order.get('status') == 'COMPLETED':
                note('CAPTURED-UNBOUND', order, '(pre-binding checkout; settle by hand)')
                if escalation_due(order):
                    escalate(order, 'PayPal payment completed but not linked to this order')
            elif paypal_order.get('status') == 'COMPLETED':
                # Captured, but not provably for this order/merchant: never attributed.
                note('CAPTURED-MISMATCH', order, '(not attributable) ' + check.error)
                if escalation_due(order):
                    escalate(order, 'PayPal payment completed but cannot be attributed')
            elif escalation_due(order):
                escalate(order, 'PayPal order attached, never captured')
            elif order.paypal_attempt_id and age_of(order) >= alert_after:
                note('ATTACHED-UNRESOLVED', order, '(PayPal status %s)' % paypal_order.get('status'))
            else:
                note('not captured', order)

        # (a2) paid orders: an additional capture whose webhook was lost or whose
        # PayPal lookup lagged. Re-asking PayPal about recently paid orders finds it.
        if opts['paid_hours']:
            paid_since = now - timedelta(hours=opts['paid_hours'])

            def paid_qs():
                return (OrderInfo.objects.filter(payment_status='PAID')
                        .exclude(paypal_order_id='')
                        .filter(pk__in=OrderPayment.objects.filter(
                            transaction_date__gte=paid_since).values('order_id')))

            for order in scan(paid_qs):
                record_extra_captures(order, 'paid order re-check')

        # (b) attempts that never produced a PayPal id: invisible to PayPal lookups.
        def no_id_qs():
            return OrderInfo.objects.filter(
                paypal_attempt_id__isnull=False, paypal_order_id='', payment_status='UNPAID')

        for order in scan(no_id_qs):
            if order.needs_review:
                continue
            age = age_of(order)
            if age >= escalate_after:
                escalate(order, 'attempt registered, PayPal id never attached')
            elif age >= alert_after:
                note('ATTEMPT-NO-ID', order, '(%d min old; check PayPal activity by hand)'
                     % (age.total_seconds() // 60))
            else:
                note('attempt-starting', order)

        summary = ', '.join('%s=%d' % kv for kv in sorted(counts.items())) or 'nothing to check'
        self.stdout.write('%s: %s' % ('APPLIED' if apply else 'DRY RUN', summary))
