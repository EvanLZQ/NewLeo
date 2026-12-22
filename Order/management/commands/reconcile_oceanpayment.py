"""Ask Oceanpayment (read-only status query) about card attempts whose result we may have
missed, and apply the answer with the SAME rules as the webhook.

    python manage.py reconcile_oceanpayment                 # report only (default)
    python manage.py reconcile_oceanpayment --apply         # settle / update / release safely
    python manage.py reconcile_oceanpayment --min-age-minutes 15 --late-days 7 --limit 200

Also (c) "late success waiting for confirmation" REVIEW attempts: a signed success claim arrived
for an attempt that was already FAILED / CLOSED and the first status query could not confirm it.
Only those (they carry service.LATE_CLAIM_NOTE) are re-queried, at most once per
--review-recheck-minutes (default 30) and only for --late-days after the claim. A confirming answer
goes through the normal settlement checks (amount, payment id, overlapping attempt, financial
flags); anything else is left alone. Every other REVIEW (refund, duplicate charge, amount
conflict, pre-authorisation, ...) is NEVER selected: staff handle those. When the window runs out
unresolved, staff get ONE e-mail per attempt: it needs handling by hand.

Looks at (a) every live attempt (INITIATING / READY / PENDING / UNKNOWN) older than
--min-age-minutes, however old, and (b) FAILED / CLOSED attempts that were closed less than
--late-days ago (counted from closed_at, not creation), so a payment that succeeds LATE is still
found. Each run takes the LEAST RECENTLY CHECKED attempts first (never-checked first; a failed
lookup also counts as a check) and reserves a quarter of --limit for late attempts, so neither
group can starve the other. payment_results:

  1  PAID-AT-GATEWAY  signed success: --apply settles it like a notice (a cancelled / changed /
                      wrong-amount order is recorded + needs_review + staff e-mail; never dropped)
 -1  PENDING          not final: attempt marked PENDING, try again later
  0  FAILED           definitive failure (never downgrades a success)
  2  NOT-FOUND        Not documented as definitive non-existence. Counted only here (never from the
                      browser / notice), only for an evidence-free attempt older than
                      OCEANPAYMENT_ATTEMPT_TTL_HOURS (3), answers spaced at least
                      OCEANPAYMENT_NOT_FOUND_MIN_SPACING_MINUTES (30) apart. After two, the attempt
                      is released (CLOSED) ONLY when OCEANPAYMENT_AUTO_RELEASE_ENABLED=true (default
                      false: staff are e-mailed once and the attempt stays protected; there is no manual
                      release in the admin)
  6 / other           UNKNOWN-CODE: logged, nothing money-related changes (still protected)
  query failed        LOOKUP-FAILED: bad signature / network / XML -> change nothing, retry

Runs whether or not OCEANPAYMENT_ENABLED is on (the kill switch stops NEW payments only; it must
not strand payments in flight) but needs the account / terminal / secure code settings. Safe to
run repeatedly.

Scheduling (NOT installed by this change). Every 10-15 minutes, dry-run first for a few days:
    */15 * * * * cd /path/to/NewLeo && docker-compose exec -T eyeloveware \
        python manage.py reconcile_oceanpayment --apply >> /var/log/elw-ocean.log 2>&1
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from Order.models import OceanPaymentAttempt, OceanPaymentEvent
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
        parser.add_argument('--review-recheck-minutes', type=int,
                            default=service.LATE_CLAIM_RECHECK_MINUTES,
                            help='minimum gap between two queries of one late-success REVIEW attempt')

    def handle(self, *args, **opts):
        missing = [p for p in config.config_problems() if 'URL' not in p and 'PUBLIC_KEY' not in p]
        if missing:
            raise CommandError('Oceanpayment is not configured: %s' % '; '.join(missing))
        now = timezone.now()
        young = now - timedelta(minutes=max(opts['min_age_minutes'], 0))
        late_from = now - timedelta(days=max(opts['late_days'], 0))
        least_recent = (F('last_checked_at').asc(nulls_first=True), 'created_at')
        live = OceanPaymentAttempt.objects.filter(
            state__in=(OceanPaymentAttempt.INITIATING, OceanPaymentAttempt.READY,
                       OceanPaymentAttempt.PENDING, OceanPaymentAttempt.UNKNOWN),
            created_at__lte=young).order_by(*least_recent)
        late = OceanPaymentAttempt.objects.filter(
            state__in=(OceanPaymentAttempt.FAILED, OceanPaymentAttempt.CLOSED)).annotate(
            ended_at=Coalesce('closed_at', 'updated_at')).filter(
            ended_at__gte=late_from).order_by(*least_recent)
        limit = max(opts['limit'], 0)
        review_list = self._late_review(now, late_from, opts['review_recheck_minutes'], limit)
        if opts['apply']:
            self._alert_expired(late_from)
        limit_left = limit - len(review_list)     # (review_list is already capped to a share)
        live_list, late_list = list(live[:limit_left]), list(late[:limit_left])
        limit = limit_left
        reserve = limit // 4                      # capacity kept for late attempts
        take_late = min(len(late_list), max(reserve, limit - len(live_list)))
        take_live = min(len(live_list), limit - take_late)
        attempts = live_list[:take_live] + late_list[:take_late] + review_list
        counts = {}
        for attempt in attempts:
            label = self._one(attempt, opts['apply'])
            counts[label] = counts.get(label, 0) + 1
            self.stdout.write('%s %s %s' % (attempt.merchant_ref, attempt.state, label))
        self.stdout.write('checked %d attempt(s): %s%s' % (
            len(attempts), ', '.join('%s=%d' % kv for kv in sorted(counts.items())) or 'nothing',
            '' if opts['apply'] else '  (dry run: nothing changed, use --apply)'))

    @staticmethod
    def _late_claims(late_from):
        """REVIEW attempts parked by a late success claim, claim (verified, non-query success
        event) not older than ``late_from``."""
        recent_claim = OceanPaymentEvent.objects.filter(
            attempt=OuterRef('pk'), verified=True, payment_status='1',
            created_at__gte=late_from).exclude(source='query')
        return OceanPaymentAttempt.objects.filter(
            state=OceanPaymentAttempt.REVIEW, note=service.LATE_CLAIM_NOTE)\
            .annotate(recent=Exists(recent_claim))

    def _late_review(self, now, late_from, recheck_minutes, limit):
        gap = now - timedelta(minutes=max(recheck_minutes, 0))
        qs = self._late_claims(late_from).filter(recent=True).filter(
            Q(last_checked_at__isnull=True) | Q(last_checked_at__lte=gap))
        # a share of --limit (a quarter, at least 1): they must not starve live attempts either
        share = min(limit, max(limit // 4, 1)) if limit else 0
        return list(qs.order_by(*(F('last_checked_at').asc(nulls_first=True), 'created_at'))[:share])

    def _alert_expired(self, late_from):
        """Late-success REVIEW attempts whose window ran out: one staff e-mail each (deduplicated)."""
        for attempt in self._late_claims(late_from).filter(recent=False)[:20]:
            service._alert(
                'Oceanpayment late success still unconfirmed for %s' % attempt.merchant_ref,
                'Attempt %s (order %s) has been waiting in REVIEW since a signed success claim and '
                'reconcile_oceanpayment could not confirm it within the window. It is NOT queried '
                'any more. Check the Oceanpayment back office and settle or refund by hand.'
                % (attempt.merchant_ref, attempt.order_id),
                'late-expired-%s' % attempt.pk)

    def _one(self, attempt, apply):
        try:
            fields = query_order(attempt.merchant_ref)
        except QueryError as exc:
            if apply:       # still a "check": rotate it behind the attempts not yet looked at
                service._touch(attempt.pk, last_checked_at=timezone.now())
            return 'LOOKUP-FAILED(%s)' % str(exc)[:60]
        label = CLASSIFY.get(str(fields.get('payment_results', '')).strip(), 'UNKNOWN-CODE')
        if not apply:
            return label
        try:
            outcome = service.apply_query_result(attempt.pk, fields, source='reconcile')
        except Exception as exc:    # one bad attempt must not stop the run
            self.stderr.write('error on %s: %s' % (attempt.merchant_ref, type(exc).__name__))
            return 'ERROR'
        return '%s -> %s' % (label, outcome)
