"""Ask Oceanpayment (read-only status query) about card attempts whose result we may have
missed, and apply the answer with the SAME rules as the webhook.

    python manage.py reconcile_oceanpayment                 # report only (default)
    python manage.py reconcile_oceanpayment --apply         # settle / update / release safely
    python manage.py reconcile_oceanpayment --min-age-minutes 15 --late-days 7 --limit 200

Looks at (a) every live attempt (INITIATING / READY / PENDING / UNKNOWN) older than
--min-age-minutes, however old, and (b) FAILED / CLOSED attempts younger than --late-days, so a
payment that succeeds LATE is still found. payment_results:

  1  PAID-AT-GATEWAY  signed success: --apply settles it like a notice (a cancelled / changed /
                      wrong-amount order is recorded + needs_review + staff e-mail; never dropped)
 -1  PENDING          not final: attempt marked PENDING, try again later
  0  FAILED           definitive failure (never downgrades a success)
  2  NOT-FOUND        Oceanpayment has no such transaction. Counted. An UNPAID attempt is released
                      (CLOSED) only when older than OCEANPAYMENT_ATTEMPT_TTL_HOURS (3) AND two
                      consecutive signed not-found answers were seen, with no payment evidence
  6 / other           UNKNOWN-CODE: logged, nothing money-related changes (still protected)
  query failed        LOOKUP-FAILED: bad signature / network / XML -> change nothing, retry

Runs whether or not OCEANPAYMENT_ENABLED is on (a kill switch must not strand payments in
flight) but needs the account / terminal / secure code settings. Safe to run repeatedly.

Scheduling (NOT installed by this change). Every 10-15 minutes, dry-run first for a few days:
    */15 * * * * cd /path/to/NewLeo && docker-compose exec -T eyeloveware \
        python manage.py reconcile_oceanpayment --apply >> /var/log/elw-ocean.log 2>&1
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from Order.models import OceanPaymentAttempt
from Order.oceanpayment import config, service
from Order.oceanpayment.client import QueryError, query_order

CLASSIFY = {'1': 'PAID-AT-GATEWAY', '-1': 'PENDING', '0': 'FAILED', '2': 'NOT-FOUND'}


class Command(BaseCommand):
    help = 'Reconcile Oceanpayment card attempts against the status query API.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='apply the answers (default: report only)')
        parser.add_argument('--min-age-minutes', type=int, default=10)
        parser.add_argument('--late-days', type=int, default=7)
        parser.add_argument('--limit', type=int, default=200)

    def handle(self, *args, **opts):
        missing = [p for p in config.config_problems() if 'URL' not in p and 'PUBLIC_KEY' not in p]
        if missing:
            raise CommandError('Oceanpayment is not configured: %s' % '; '.join(missing))
        now = timezone.now()
        young = now - timedelta(minutes=max(opts['min_age_minutes'], 0))
        late_from = now - timedelta(days=max(opts['late_days'], 0))
        live = OceanPaymentAttempt.objects.filter(
            state__in=(OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY,
                       OceanPaymentAttempt.PENDING, OceanPaymentAttempt.UNKNOWN),
            created_at__lte=young)
        late = OceanPaymentAttempt.objects.filter(
            state__in=(OceanPaymentAttempt.FAILED, OceanPaymentAttempt.CLOSED),
            created_at__gte=late_from)
        attempts = list(live.order_by('created_at')[:opts['limit']])
        attempts += list(late.order_by('created_at')[:max(opts['limit'] - len(attempts), 0)])
        counts = {}
        for attempt in attempts:
            label = self._one(attempt, opts['apply'])
            counts[label] = counts.get(label, 0) + 1
            self.stdout.write('%s %s %s' % (attempt.merchant_ref, attempt.state, label))
        self.stdout.write('checked %d attempt(s): %s%s' % (
            len(attempts), ', '.join('%s=%d' % kv for kv in sorted(counts.items())) or 'nothing',
            '' if opts['apply'] else '  (dry run: nothing changed, use --apply)'))

    def _one(self, attempt, apply):
        try:
            fields = query_order(attempt.merchant_ref)
        except QueryError as exc:
            return 'LOOKUP-FAILED(%s)' % str(exc)[:60]
        label = CLASSIFY.get(str(fields.get('payment_results', '')).strip(), 'UNKNOWN-CODE')
        if not apply:
            return label
        try:
            outcome = service.apply_query_result(attempt.pk, fields)
        except Exception as exc:    # one bad attempt must not stop the run
            self.stderr.write('error on %s: %s' % (attempt.merchant_ref, type(exc).__name__))
            return 'ERROR'
        return '%s -> %s' % (label, outcome)
