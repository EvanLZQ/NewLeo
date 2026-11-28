"""Send "How are your glasses?" review invitations for delivered orders.

Safe to run as often as you like (e.g. hourly from cron): each order is
invited at most once. See Review/invites.py.

    python manage.py send_review_invites                 # settings defaults
    python manage.py send_review_invites --days 7        # delay after delivery
    python manage.py send_review_invites --dry-run       # list, send nothing
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from Review.invites import due_orders, send_invite_for_order


class Command(BaseCommand):
    help = 'Email review invitations for orders delivered N days ago (idempotent).'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=None,
                            help='Days after delivery (default: settings.REVIEW_INVITE_DELAY_DAYS).')
        parser.add_argument('--max-age-days', type=int, default=None,
                            help='Ignore deliveries older than this (default REVIEW_INVITE_MAX_AGE_DAYS).')
        parser.add_argument('--limit', type=int, default=200, help='At most this many emails per run.')
        parser.add_argument('--dry-run', action='store_true', help='Only list the orders that are due.')

    def handle(self, *args, **opts):
        delay = settings.REVIEW_INVITE_DELAY_DAYS if opts['days'] is None else opts['days']
        max_age = settings.REVIEW_INVITE_MAX_AGE_DAYS if opts['max_age_days'] is None else opts['max_age_days']
        if delay < 0 or max_age < delay:
            raise CommandError('--days must be >= 0 and --max-age-days >= --days')

        counts = {}
        for order in due_orders(delay_days=delay, max_age_days=max_age)[:max(opts['limit'], 0)]:
            result = send_invite_for_order(order, delivered_at=order.delivered_at, dry_run=opts['dry_run'])
            counts[result] = counts.get(result, 0) + 1
            if opts['verbosity'] >= 2 or opts['dry_run']:
                self.stdout.write(f'{order.order_number}\t{order.email}\tdelivered {order.delivered_at:%Y-%m-%d}\t{result}')
        summary = ', '.join(f'{k}={v}' for k, v in sorted(counts.items())) or 'nothing due'
        self.stdout.write(f'send_review_invites (delay {delay}d, max age {max_age}d): {summary}')
