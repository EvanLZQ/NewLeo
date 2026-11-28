"""Review invitations. The reviews themselves are Product.ProductReview."""
from django.db import models


class ReviewInvite(models.Model):
    """At most one invitation per order (OneToOne = the "never twice" guard).

    Written by `send_review_invites` / the admin "Send review invite now"
    action (Review/invites.py). Only a SHA-256 hash of the link token is
    stored; the raw token exists only inside the email that was sent.
    """
    STATUS_PENDING = 'pending'
    STATUS_SENT = 'sent'
    STATUS_FAILED = 'failed'
    STATUS_SKIPPED = 'skipped'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SENT, 'Sent'),
        (STATUS_FAILED, 'Failed (will retry)'),
        (STATUS_SKIPPED, 'Skipped'),
    ]

    order = models.OneToOneField(
        'Order.OrderInfo', on_delete=models.CASCADE, related_name='review_invite')
    email = models.EmailField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    skip_reason = models.CharField(max_length=40, blank=True, default='')
    # When the order was first marked delivered (from Order.OrderStatusEvent).
    delivered_at = models.DateTimeField(null=True, blank=True)
    token_hash = models.CharField(max_length=64, unique=True, null=True, blank=True, editable=False)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.TextField(blank=True, default='')
    # Set while one process is sending, so two cron runs can't both send.
    claimed_at = models.DateTimeField(null=True, blank=True, editable=False)
    sent_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # First time a review was submitted through the link.
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Review invite for {self.order_id} ({self.status})'

    class Meta:
        db_table = 'ReviewInvite'
        verbose_name = 'Review invitation'
        verbose_name_plural = 'Review invitations'
        ordering = ['-created_at']


class ReviewInviteOptOut(models.Model):
    """Addresses that asked not to get review invitations (lower-cased)."""
    email = models.EmailField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.email

    class Meta:
        db_table = 'ReviewInviteOptOut'
        verbose_name = 'Review invitation opt-out'
        verbose_name_plural = 'Review invitation opt-outs'
