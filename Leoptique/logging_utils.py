"""Logging helpers (audit P2-9): admin alert emails without request data
(cookies, headers and POST bodies hold session ids and customers' details),
and a flood guard so a burst of errors cannot mail-bomb the owner."""
import logging
import threading
import time

from django.utils.log import AdminEmailHandler


class NoRequestAdminEmailHandler(AdminEmailHandler):
    """AdminEmailHandler that never attaches the request to the report."""

    def emit(self, record):
        record.request = None
        super().emit(record)


class MaxPerMinuteFilter(logging.Filter):
    """Lets at most `limit` records per minute through (per process)."""

    def __init__(self, limit=5):
        super().__init__()
        self.limit = int(limit)
        self._lock = threading.Lock()
        self._window_start = 0.0
        self._count = 0

    def filter(self, record):
        now = time.monotonic()
        with self._lock:
            if now - self._window_start >= 60:
                self._window_start, self._count = now, 0
            self._count += 1
            return self._count <= self.limit
