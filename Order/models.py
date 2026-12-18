import uuid

from django.db import models
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db.models import Sum
from Order.service.order_service import OrderService

# Create your models here.

__all__ = ['OrderInfo',
           'OrderImage', 'OrderUpdates', 'CompleteSet', 'OrderPayment',
           'OceanPaymentAttempt', 'OceanPaymentEvent']


class OrderInfo(models.Model):
    product = models.ManyToManyField(
        'Product.ProductInstance', through='Order.OrderLineItem', blank=True)
    email = models.EmailField()
    customer = models.ForeignKey('Customer.CustomerInfo', null=True,
                                 on_delete=models.SET_NULL, blank=True, related_name='order')
    coupon_used = models.ForeignKey(
        'General.Coupon', null=True, on_delete=models.SET_NULL, blank=True, related_name='order')
    order_number = models.CharField(max_length=20, db_index=True)
    order_status = models.CharField(max_length=50, db_index=True,
                                    choices=[('NULL', 'Null'), ('PROCESSING', 'Processing'), ('SHIPPED', 'Shipped'),
                                             ('DELIVERED', 'Delivered'), ('COMPLETE', 'Complete'), ('CANCELED', 'Canceled'), ('REFUND', 'Refund')], default='PROCESSING')
    # A guest pending order remembers the guest cart its session named when
    # it was created (written in the order's own transaction). The sign-in
    # merge of that cart consumes it, so a merge that overlaps the checkout
    # still finds the session's own order. A plain id (no FK): nothing locks
    # the cart row, and the cart may be deleted after the merge.
    guest_cart_ref = models.PositiveBigIntegerField(null=True, blank=True, db_index=True, editable=False)
    refound_status = models.CharField(max_length=20, blank=True)
    # max_digits 8 (was 5 = $999.99 cap): a refund or shipping charge above
    # that used to abort the save with a DataError.
    refound_amount = models.DecimalField(
        max_digits=8, decimal_places=2, blank=True)
    payment_status = models.CharField(max_length=50, db_index=True,
                                      choices=[('UNPAID', 'Unpaid'), ('PAID', 'Paid'), ('PROCESSING', 'Processing'), ('NULL', 'Null')], default='UNPAID')
    payment_type = models.CharField(max_length=20, null=True)
    # TODO email model
    # email_send_list
    order_device = models.CharField(max_length=50,
                                    choices=[('WINDOWS', 'Windows'), ('MACOS', 'Mac OS'), ('ANDROID', 'Android'), ('IOS', 'ios'), ('UNKNOWN', 'Unknown')], default='UNKNOWN')
    store_credit_used = models.DecimalField(
        max_digits=5, decimal_places=2, default=0)
    store_credit_gained = models.DecimalField(
        max_digits=5, decimal_places=2, default=0)
    shipping_company = models.CharField(max_length=50, blank=True)
    tracking_number = models.CharField(max_length=50, blank=True)
    shipping_cost = models.DecimalField(
        max_digits=8, decimal_places=2, blank=True)
    # US-only import/customs surcharge — 15% of sub_total, $9 minimum (see
    # OrderService.calculate_customs_fee). max_digits=6 (not 5, like
    # shipping_cost) because 15% of a large sub_total can exceed $999.99.
    customs_fee = models.DecimalField(
        max_digits=6, decimal_places=2, default=0, blank=True)
    # Combined coupon savings ("you saved"), written at checkout. Wider than
    # the old numeric(5,2): frame + lens + order + shipping discounts are
    # stored together, so two discounted pairs can exceed $999.99 and the
    # UPDATE would abort the whole checkout transaction.
    discount = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    accessory_total = models.DecimalField(
        max_digits=5, decimal_places=2, default=0)
    sub_total = models.DecimalField(max_digits=6, decimal_places=2)
    total_amount = models.DecimalField(max_digits=6, decimal_places=2)
    comment = models.TextField()
    address = models.ForeignKey(
        'General.Address', null=True, on_delete=models.SET_NULL)
    issue_order = models.BooleanField(default=False)
    # PayPal order id the browser reported for this checkout attempt (set by
    # POST attach_paypal_order before the capture). It is what lets the
    # server find a captured-but-unconfirmed payment later (cancel guard,
    # webhook, `manage.py reconcile_paypal_orders`). Untrusted until the
    # PayPal API confirms it is bound to this order (custom_id/invoice_id).
    paypal_order_id = models.CharField(max_length=100, blank=True, default='', db_index=True)
    # Durable payment-attempt marker (PayPal hardening). Written, and committed,
    # by begin_paypal_attempt BEFORE the browser asks PayPal to create an order,
    # so "a PayPal order may exist for this checkout" is known locally even when
    # the PayPal id never reaches us. An order with a marker, a PayPal id, a
    # payment record or a review flag is never auto-cancelled (see
    # Order.payments.cancellation_block_reason). The attempt id is an
    # idempotency/concurrency token, NOT proof of ownership.
    paypal_attempt_id = models.UUIDField(null=True, blank=True, editable=False)
    paypal_attempt_started_at = models.DateTimeField(null=True, blank=True, editable=False)
    # NULL = legacy / unclassified checkout (created before, or by a bundle that
    # predates, the attempt protocol: protected from cancellation). 2 = created
    # under the mandatory attempt protocol.
    paypal_checkout_version = models.PositiveSmallIntegerField(
        null=True, blank=True, editable=False)
    # Money was captured but the order cannot be shipped as-is (it was
    # cancelled, lost its items, or its total changed). Staff must resolve it
    # by hand: ship, or refund in PayPal. See Order/payments.py.
    needs_review = models.BooleanField(default=False, db_index=True)
    review_note = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.order_number

    def save(self, *args, **kwargs):
        # Auto-populate email from the linked customer whenever email is blank.
        # Try .email first, fall back to .username (EmailField with the actual address).
        if not self.email and self.customer_id:
            self.email = self.customer.email or self.customer.username or ''
        # Admin path sets _skip_totals=True to avoid re-pricing historical orders.
        if not getattr(self, '_skip_totals', False):
            OrderService.update_order_totals(self)
        super(OrderInfo, self).save(*args, **kwargs)

    class Meta:
        db_table = 'OrderInfo'
        verbose_name = 'Order'
        verbose_name_plural = 'Orders'
        constraints = [
            # Customers, PayPal binding (custom_id / invoice_id), the webhook
            # and order tracking all identify an order by its number. A blank
            # number (legacy / hand-made rows) is exempt.
            models.UniqueConstraint(
                fields=['order_number'], condition=~models.Q(order_number=''),
                name='uniq_orderinfo_order_number'),
        ]


class OrderImage(models.Model):
    order = models.ForeignKey(
        'Order.OrderInfo', on_delete=models.CASCADE)
    image_type = models.CharField(max_length=20)
    name = models.CharField(max_length=20)
    path = models.URLField()
    description = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'OrderImage'
        verbose_name = 'Order Image'
        verbose_name_plural = 'Order Images'


class OrderStatusEvent(models.Model):
    """
    One row each time an order's order_status is set (including its first
    value at creation) — written by Order/signals.py. Feeds the dated
    progress timeline on the public /order_tracking page; OrderUpdates
    (below) has no timestamp, so it can't. Orders created before this
    table existed simply have no events (their timeline still shows the
    right stage, just without dates).
    """
    order = models.ForeignKey(
        'Order.OrderInfo', on_delete=models.CASCADE, related_name='status_events')
    status = models.CharField(max_length=50)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'OrderStatusEvent'
        ordering = ['created_at', 'id']


class OrderUpdates(models.Model):
    order = models.ForeignKey(
        'Order.OrderInfo', on_delete=models.CASCADE)
    title = models.CharField(max_length=50)
    details = models.TextField()
    by = models.CharField(max_length=50)

    class Meta:
        db_table = 'OrderUpdates'
        verbose_name = 'Order Update'
        verbose_name_plural = 'Order Updates'


class OrderPayment(models.Model):
    PAYMENT_GATEWAYS = [
        ('paypal', 'PayPal'),
        ('ocean_payment', 'Ocean Payment'),
        # ... other gateways
    ]

    PAYMENT_METHODS = [
        ('credit_card', 'Credit Card'),
        ('debit_card', 'Debit Card'),
        # ... other methods
    ]

    TRANSACTION_STATUSES = [
        ('processing', 'Processing'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
        # ... other statuses
    ]

    transaction_id = models.CharField(
        max_length=50, unique=True, db_index=True, verbose_name="Transaction ID")
    customer = models.ForeignKey(
        'Customer.CustomerInfo', on_delete=models.SET_NULL, null=True,
        verbose_name="Customer")
    order = models.ForeignKey(
        'Order.OrderInfo', on_delete=models.SET_NULL, null=True,
        verbose_name="Order")
    payment_gateway = models.CharField(
        max_length=20, blank=True, choices=PAYMENT_GATEWAYS,
        verbose_name="Payment Gateway")
    payment_method = models.CharField(
        max_length=20, blank=True, choices=PAYMENT_METHODS,
        verbose_name="Payment Method")
    transaction_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, validators=[MinValueValidator(0)],
        verbose_name="Transaction Amount")
    currency = models.CharField(
        max_length=10, default='USD', verbose_name="Currency")
    transaction_status = models.CharField(
        max_length=20, default='processing', db_index=True, choices=TRANSACTION_STATUSES,
        verbose_name="Transaction Status")
    transaction_date = models.DateTimeField(
        auto_now_add=True, db_index=True, verbose_name="Transaction Date")
    payer_email = models.EmailField(blank=True, verbose_name="Payer Email")
    gateway_transaction_id = models.CharField(
        max_length=100, blank=True, verbose_name="Gateway Transaction ID")
    payment_response = models.JSONField(
        blank=True, null=True, default=dict, verbose_name="Payment Response")

    class Meta:
        db_table = "Payment"
        verbose_name = "Payment"
        verbose_name_plural = "Payments"


# Transaction tables:

class OrderHasAddress(models.Model):
    address = models.ForeignKey(
        'General.Address', on_delete=models.CASCADE)
    order = models.ForeignKey(
        'Order.OrderInfo', on_delete=models.CASCADE)

    class Meta:
        db_table = 'order_has_address'


class OrderLineItem(models.Model):
    product = models.ForeignKey(
        'Product.ProductInstance', on_delete=models.PROTECT)
    order = models.ForeignKey(
        'Order.OrderInfo', on_delete=models.CASCADE)
    quantity = models.IntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(99)], default=0)

    class Meta:
        db_table = 'order_line_item'


class CompleteSet(models.Model):
    order = models.ForeignKey(
        'Order.OrderInfo', on_delete=models.SET_NULL, null=True)
    frame = models.ForeignKey(
        'Product.ProductInstance', on_delete=models.PROTECT)
    lens_type = models.ForeignKey(
        'lens_workflow.LensType',
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='complete_sets',
    )
    function_path = models.ForeignKey(
        'lens_workflow.LensFunctionPath',
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='complete_sets',
    )
    tint_type = models.ForeignKey(
        'lens_workflow.LensFunctionPath',
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='complete_sets_as_tint',
        help_text="Set only when function_path is the Sun function: the specific "
                  "tint-type LensFunctionPath (Solid/Gradient/Mirrored/Polarized) the "
                  "customer picked. Its extra_price stacks on top of function_path's own "
                  "(the Sun base price) — both are added into sub_total independently.",
    )
    index_option = models.ForeignKey(
        'lens_workflow.LensIndexOption',
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='complete_sets',
    )
    color_option = models.ForeignKey(
        'lens_workflow.LensColorOption',
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='complete_sets',
    )
    coatings = models.ManyToManyField(
        'lens_workflow.LensCoating',
        blank=True,
        related_name='complete_sets',
        help_text="At most one of any coatings sharing a non-empty exclusive_group "
                  "(e.g. Oleophobic/Hydrophobic) — enforced in lens_workflow's views, "
                  "not at the database level.",
    )
    reader_strength = models.ForeignKey(
        'lens_workflow.LensReaderStrength',
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='complete_sets',
        help_text="Set only for LensType.is_reader orders — the one choice a readymade "
                  "reader makes.",
    )
    density = models.CharField(max_length=50, blank=True, null=True)
    prescription = models.ForeignKey(
        'Prescription.PrescriptionInfo',
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    prescription_upload = models.ForeignKey(
        'Prescription.PrescriptionUpload',
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name='complete_sets',
        help_text="Photo or PDF of the shopper's paper prescription, uploaded "
                  "on the lens page. Optional; the typed prescription above is "
                  "still what prices the lens.",
    )
    # Who created this cart item (security fix 2026-11-11). Only the creator
    # can claim it into a cart before it is in one; see Order/ownership.py.
    created_by = models.ForeignKey(
        'Customer.CustomerInfo', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_complete_sets', editable=False)
    # Signed-out creator: random per-session token kept server-side in the
    # Django session. Never returned by the API.
    guest_token = models.CharField(
        max_length=64, blank=True, default='', db_index=True, editable=False)
    saved_for_later = models.BooleanField(default=False)
    # ── Lens pricing v2 ─────────────────────────────────────────────────────
    # A cart item made by the v2 lens flow stores its choice here instead of
    # the legacy step FKs above, e.g. {"category": "SINGLE_VISION",
    # "lens_type": "SUN", "tint": "GRADIENT", "color": "gray", "depth": 50,
    # "coating": "N", "line": "economic", "index": "1.60"} or, for Readers,
    # {"category": "READERS", "power": "1.25", "coating": "BLUE"}.
    # Priced by lens_workflow.pricing_v2.cart with the ACTIVE price version
    # while the item is in an open cart (boss Q15=A); the snapshot fields
    # below record what was charged.
    lens_selection = models.JSONField(null=True, blank=True)
    lens_line = models.CharField(max_length=40, blank=True, default='')
    price_version = models.ForeignKey(
        'lens_workflow.PriceTableVersion', on_delete=models.PROTECT,
        null=True, blank=True, related_name='complete_sets')
    # Prescription after minus-cylinder transposition + per-eye table, used
    # for pricing only. The lab still gets the original `prescription`.
    pricing_rx = models.JSONField(null=True, blank=True)
    price_snapshot = models.JSONField(null=True, blank=True)
    # max_digits=8: one pair can exceed $999.99 once the price sheet is in
    # use (high-index progressive photochromic cells reach $589.95 before
    # the frame, prism, and any coating the sheet does not include).
    sub_total = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    sub_color = models.CharField(max_length=50, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # #8: one "Add to Cart" press and its retries. Set only by the storefront's
    # keyed create; NULL for legacy creates, admin and seed rows. Never
    # returned by the API. Cleared when the pair is edited.
    add_key = models.UUIDField(null=True, blank=True, editable=False)
    # sha256 of the canonical pair config the key was first used with.
    # Nullable on purpose so a rolled-back codebase can still INSERT.
    add_fingerprint = models.CharField(max_length=64, null=True, blank=True, editable=False)

    def save(self, *args, **kwargs):
        self.sub_total = OrderService.calculate_complete_set_sub_total(self)
        super(CompleteSet, self).save(*args, **kwargs)

    class Meta:
        db_table = 'CompleteSet'
        constraints = [
            models.UniqueConstraint(
                fields=['add_key'], condition=models.Q(add_key__isnull=False),
                name='completeset_add_key_uniq'),
        ]
        verbose_name = 'Complete Set'
        verbose_name_plural = 'Complete Sets'


# class OrderCompletePrescription(models.Model):
#     completeSet = models.ForeignKey(
#         'Order.CompleteSet', on_delete=models.CASCADE)
#     prescription = models.ForeignKey(
#         'Prescription.PrescriptionInfo', on_delete=models.CASCADE)

#     class Meta:
#         db_table = 'order_complete_prescription'


# ── Oceanpayment (embedded card) ─────────────────────────────────────────────────

class OceanPaymentAttempt(models.Model):
    """One card-payment attempt for an order (Order/oceanpayment/).

    Written, and committed, BEFORE the signed parameters are returned to the browser, so "an
    Oceanpayment transaction may exist for this order" is known locally even if the browser
    never reports back. A LIVE attempt (see LIVE_STATES) protects the order from every cancel
    path and excludes a PayPal attempt (Order.payments); at most one live attempt exists per
    order (partial unique constraint over ACTIVE_STATES, plus the OrderInfo row lock); a REVIEW
    attempt is live (protects the order) but never blocks one."""
    INITIATING, READY, PENDING, FAILED = 'INITIATING', 'READY', 'PENDING', 'FAILED'
    SUCCEEDED, REVIEW, UNKNOWN, CLOSED = 'SUCCEEDED', 'REVIEW', 'UNKNOWN', 'CLOSED'
    STATES = [(s, s.title()) for s in (
        INITIATING, READY, PENDING, FAILED, SUCCEEDED, REVIEW, UNKNOWN, CLOSED)]
    # States in which money may still appear (or staff still have to decide). Protects the order
    # from cancel / PayPal / a new card prepare (Order.payments.live_ocean_attempt_exists).
    LIVE_STATES = (INITIATING, READY, PENDING, UNKNOWN, REVIEW)
    # States that occupy the single "active attempt" slot of the order (partial unique
    # constraint). REVIEW is deliberately NOT here: a verified late payment that must be parked
    # for staff may never collide with a replacement attempt (that would roll the payment back).
    ACTIVE_STATES = (INITIATING, READY, PENDING, UNKNOWN)
    METHODS = [('card', 'Card'), ('applepay', 'Apple Pay'), ('googlepay', 'Google Pay')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey('Order.OrderInfo', on_delete=models.PROTECT,
                              related_name='ocean_attempts')
    # (no ``choices=``: Leoptique's admin_zh test requires a zh entry for every choices field;
    # these are machine states of a read-only audit table, see METHODS / STATES)
    method = models.CharField(max_length=12, default='card')
    terminal = models.CharField(max_length=20)
    merchant_ref = models.CharField(max_length=50, unique=True)
    state = models.CharField(max_length=12, default=INITIATING, db_index=True)
    expected_amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='USD')
    payment_id = models.CharField(max_length=50, blank=True, default='', db_index=True)
    idempotency_key = models.CharField(max_length=64)
    billing_snapshot = models.JSONField(default=dict, blank=True)
    not_found_count = models.PositiveSmallIntegerField(default=0)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_not_found_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'OceanPaymentAttempt'
        constraints = [
            models.UniqueConstraint(
                fields=['order'], name='uniq_live_ocean_attempt_per_order',
                condition=models.Q(state__in=('INITIATING', 'READY', 'PENDING', 'UNKNOWN'))),
            models.UniqueConstraint(
                fields=['order', 'idempotency_key'], name='uniq_ocean_attempt_idem_key'),
        ]

    def __str__(self):
        return '%s [%s]' % (self.merchant_ref, self.state)


class OceanPaymentEvent(models.Model):
    """A signed (or rejected) message from Oceanpayment: notice, back-POST or status query.
    ``payload`` keeps only whitelisted, non-secret fields (the card number is already masked by
    Oceanpayment); never the signature, the secure code or billing data. ``payload_hash`` dedupes
    redeliveries of the same verified message."""
    SOURCES = [('notice', 'Notice'), ('back', 'Back URL'), ('query', 'Query')]

    attempt = models.ForeignKey(OceanPaymentAttempt, null=True, blank=True,
                                on_delete=models.PROTECT, related_name='events')
    source = models.CharField(max_length=10)
    notice_type = models.CharField(max_length=40, blank=True, default='')
    verified = models.BooleanField(default=False)
    payment_id = models.CharField(max_length=50, blank=True, default='', db_index=True)
    payment_status = models.CharField(max_length=10, blank=True, default='')
    payload = models.JSONField(default=dict, blank=True)
    payload_hash = models.CharField(max_length=64, db_index=True)
    outcome = models.CharField(max_length=60, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'OceanPaymentEvent'
        constraints = [
            models.UniqueConstraint(fields=['source', 'payload_hash'],
                                    name='uniq_ocean_event_source_hash'),
        ]
        ordering = ['-id']

    def __str__(self):
        return '%s %s %s' % (self.source, self.notice_type, self.payment_id)
