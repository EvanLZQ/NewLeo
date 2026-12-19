from django.db import models, transaction
from django.core.validators import MinValueValidator, MaxValueValidator

# Create your models here.


class Address(models.Model):
    customer = models.ForeignKey(
        'Customer.CustomerInfo', on_delete=models.CASCADE, related_name='addresses', null=True, blank=True)
    full_name = models.CharField(max_length=50)
    phone = models.CharField(max_length=20)
    address = models.CharField(max_length=200)
    city = models.CharField(max_length=50)
    province_state = models.CharField(max_length=50)
    country = models.CharField(max_length=50)
    post_code = models.CharField(max_length=10)
    instruction = models.TextField(blank=True, null=True)
    default_address = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.full_name}, {self.address}, {self.city}"

    def save(self, *args, **kwargs):
        # Default-address bookkeeping belongs to the address BOOK only. An
        # unowned row (customer=None: a guest / order snapshot) is never a
        # default and never touches another unowned row's flag (it used to
        # count and rewrite every unowned address).
        if self.customer_id is None:
            self.default_address = False
        else:
            with transaction.atomic():
                # Check if this is the only address for the customer
                if Address.objects.filter(customer=self.customer).count() == 0:
                    # This is the only address, so set it as default
                    self.default_address = True
                elif self.default_address:
                    # If this is not the only address but is being set as default,
                    # unset the default for other addresses
                    Address.objects.filter(customer=self.customer, default_address=True).exclude(
                        id=self.id).update(default_address=False)

        super(Address, self).save(*args, **kwargs)

    class Meta:
        db_table = 'Address'
        verbose_name = 'Address'
        verbose_name_plural = 'Addresses'


class Coupon(models.Model):
    DISCOUNT_TYPE = [
        ("Percentage", "Percentage"), ("Amount", "Amount")
    ]
    code = models.CharField(max_length=50, unique=True)
    description = models.TextField(max_length=1000, null=True, blank=True)
    img_url = models.URLField(max_length=200, blank=True, null=True)
    expire_date = models.DateField(null=True, blank=True)
    online = models.BooleanField(default=False)
    # applied product list
    applied_product = models.ManyToManyField(
        "Product.ProductInstance", related_name='coupons', blank=True)
    # valid customer list
    valid_customer = models.ManyToManyField(
        "Customer.CustomerInfo", related_name='coupons', blank=True)
    # discount type for frame
    frame_discount_type = models.CharField(
        max_length=50, choices=DISCOUNT_TYPE, default="Percentage")
    # discount amount for frame
    frame_discount_amount = models.DecimalField(
        max_digits=5, decimal_places=2, default=0)
    # discount type for lens
    lens_discount_type = models.CharField(
        max_length=50, choices=DISCOUNT_TYPE, default="Percentage")
    # discount amount for lens
    lens_discount_amount = models.DecimalField(
        max_digits=5, decimal_places=2, default=0)
    # discount type for shipping
    shipping_discount_type = models.CharField(
        max_length=50, choices=DISCOUNT_TYPE, default="Percentage")
    # discount amount for shipping
    shipping_discount_amount = models.DecimalField(
        max_digits=5, decimal_places=2, default=0)
    # discount type for order
    order_discount_type = models.CharField(
        max_length=50, choices=DISCOUNT_TYPE, default="Percentage")
    # discount amount for order
    order_discount_amount = models.DecimalField(
        max_digits=5, decimal_places=2, default=0)
    # ── Usage / eligibility rules (all optional; empty = no restriction, so a
    # coupon created before these fields existed behaves exactly as it did) ──
    # First day the coupon works (site timezone, America/Toronto, inclusive).
    valid_from = models.DateField(
        null=True, blank=True,
        help_text='First day the coupon can be used (inclusive, Toronto time). Empty = valid immediately.')
    # Smallest merchandise subtotal (frames + lenses, before THIS coupon's
    # discount, excluding shipping and the customs fee) the coupon applies to.
    min_order_amount = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text='Minimum merchandise subtotal (before this coupon, excluding shipping and customs). Empty = no minimum.')
    # Ceiling on the coupon's merchandise discount (item + order level).
    # The shipping discount is not part of the cap.
    max_discount_amount = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text='Cap on the total merchandise discount (shipping discount excluded). Empty = no cap.')
    # Total number of PAID orders that may use the coupon (null = unlimited).
    usage_limit_total = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Max number of PAID orders that may use this coupon. Empty = unlimited.')
    # PAID orders per customer account / order email (null = unlimited).
    usage_limit_per_customer = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Max PAID orders per customer account / order email. Empty = unlimited.')
    # Reserved: allow the coupon on top of a BOGO promotion. NOT active yet --
    # today a coupon and BOGO never combine (the bigger saving wins).
    stackable_with_bogo = models.BooleanField(
        default=False,
        help_text='NOT ACTIVE YET: a coupon never combines with BOGO today (the bigger saving wins).')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.code

    def clean(self):
        from django.core.exceptions import ValidationError
        errors = {}
        if self.valid_from and self.expire_date and self.valid_from > self.expire_date:
            errors['valid_from'] = '生效日期不能晚于过期日期'
        for kind in ('frame', 'lens', 'shipping', 'order'):
            if (getattr(self, f'{kind}_discount_type') == 'Percentage'
                    and (getattr(self, f'{kind}_discount_amount') or 0) > 100):
                errors[f'{kind}_discount_amount'] = '百分比折扣不能超过 100'
        if self.usage_limit_total is not None and self.usage_limit_total < 1:
            errors['usage_limit_total'] = '总使用次数上限至少为 1（留空 = 不限）'
        if (self.usage_limit_per_customer is not None
                and self.usage_limit_per_customer < 1):
            errors['usage_limit_per_customer'] = '每人使用次数上限至少为 1（留空 = 不限）'
        for f in ('min_order_amount', 'max_discount_amount'):
            v = getattr(self, f)
            if v is not None and v < 0:
                errors[f] = '不能为负数'
        if errors:
            raise ValidationError(errors)

    class Meta:
        db_table = 'Coupon'
        verbose_name = 'Coupon'
        verbose_name_plural = 'Coupons'
        permissions = [
            ('can_edit_coupon_rules', '可修改优惠券规则'),
        ]


class CouponRedemption(models.Model):
    """One row per PAID order that used a coupon (the usage ledger).

    Written only by Order.payments.settle_order_payment, inside its atomic block,
    so pending / cancelled / needs-review orders never count. Unique per order
    => settling the same order twice cannot double count."""
    coupon = models.ForeignKey(
        Coupon, on_delete=models.PROTECT, related_name='redemptions')
    order = models.OneToOneField(
        'Order.OrderInfo', on_delete=models.CASCADE, related_name='coupon_redemption')
    # Normalised (trimmed, lowercase) order email at the time of payment.
    email = models.EmailField(blank=True, default='')
    customer = models.ForeignKey(
        'Customer.CustomerInfo', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='coupon_redemptions')
    discount_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.coupon_id} / order {self.order_id}'

    class Meta:
        db_table = 'CouponRedemption'
        verbose_name = 'Coupon Redemption'
        verbose_name_plural = 'Coupon Redemptions'
        indexes = [
            models.Index(fields=['coupon', 'email'], name='couponred_coupon_email'),
            models.Index(fields=['coupon', 'customer'], name='couponred_coupon_customer'),
        ]


class ImageUpload(models.Model):
    title = models.CharField(max_length=150)
    image = models.ImageField(upload_to='uploaded_images/')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'ImageUpload'
        verbose_name = 'Image Upload'
        verbose_name_plural = 'Image Uploads'


class CurrencyConversion(models.Model):
    currency = models.CharField(max_length=50)
    symbol = models.CharField(max_length=50)
    rate = models.DecimalField(max_digits=10, decimal_places=5)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.currency

    class Meta:
        db_table = 'CurrencyConversion'
        verbose_name = 'Currency Conversion'
        verbose_name_plural = 'Currency Conversions'


class FAQ(models.Model):
    title = models.CharField(max_length=500)
    content = models.TextField()
    img_url = models.TextField(blank=True, null=True)
    # No ordering control previously existed — the page just showed
    # whatever order rows happened to be inserted in. Lower sorts first;
    # ties fall back to insertion order via `id` (see Meta.ordering).
    sort_order = models.IntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.title

    class Meta:
        db_table = 'FAQ'
        verbose_name = 'Question and Answer'
        verbose_name_plural = 'Questions and Answers'
        ordering = ['sort_order', 'id']


class PageImage(models.Model):
    title = models.CharField(max_length=100)
    image = models.ImageField(upload_to='page_images/')
    page = models.CharField(max_length=200)
    section = models.CharField(max_length=200)
    order = models.IntegerField(validators=[MaxValueValidator(
        20), MinValueValidator(1)], default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.title

    class Meta:
        db_table = "PageImage"
        verbose_name = 'Page Image'
        verbose_name_plural = 'Page Images'


class ContentCard(models.Model):
    PLACEMENT_CHOICES = [
        ('listing_banner',  'Listing Banner'),
        ('listing_banner_sunglasses', 'Listing Banner - Sunglasses'),
        ('listing_banner_clipon',     'Listing Banner - Clip-On'),
        ('listing_grid',    'Listing Grid Card'),
        ('mega_menu_promo', 'Mega Menu Promo'),
        ('homepage_banner', 'Homepage Banner'),
        ('pdp_related',     'PDP Related Section'),
    ]

    title      = models.CharField(max_length=200)
    subtitle   = models.CharField(max_length=300, blank=True)
    image      = models.ImageField(upload_to='content_cards/')
    link       = models.CharField(max_length=500, blank=True)
    link_label = models.CharField(max_length=100, blank=True)
    placement  = models.CharField(max_length=50, choices=PLACEMENT_CHOICES, db_index=True)
    sort_order = models.PositiveSmallIntegerField(default=0, db_index=True)
    is_active  = models.BooleanField(default=True)
    start_at   = models.DateTimeField(null=True, blank=True)
    end_at     = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.start_at and self.end_at and self.start_at >= self.end_at:
            raise ValidationError({'end_at': 'end_at must be after start_at.'})

    def __str__(self):
        return f'{self.placement} — {self.title}'

    class Meta:
        db_table = 'ContentCard'
        ordering = ['placement', 'sort_order', 'id']
        verbose_name = 'Content Card'
        verbose_name_plural = 'Content Cards'


class NewsletterSubscriber(models.Model):
    email = models.EmailField(unique=True)
    subscribed_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)
    # The one welcome coupon issued to this address (one-to-one = a second
    # coupon for the same subscriber is impossible at the DB level).
    coupon = models.OneToOneField(
        Coupon, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='newsletter_subscriber',
        help_text='The one-time welcome coupon issued to this subscriber.')
    # Set only once the welcome-coupon email was actually handed to the mail backend.
    coupon_emailed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.email

    class Meta:
        db_table = 'NewsletterSubscriber'
        verbose_name = 'Newsletter Subscriber'
        verbose_name_plural = 'Newsletter Subscribers'


class WelcomeCouponSettings(models.Model):
    """Singleton (one row, pk=1) with the rules of the newsletter welcome
    coupon. Edited in the admin; a new subscriber's Coupon is created from
    these values (copied, so later edits never change coupons already sent)."""
    SCOPE_CHOICES = [
        ('order', 'Whole order (frames + lenses)'),
        ('frame', 'Frames only'),
        ('lens', 'Lenses only'),
    ]
    singleton_key = models.PositiveSmallIntegerField(
        default=1, unique=True, editable=False)
    is_enabled = models.BooleanField(
        default=True, help_text='Off = the subscribe popup gives no coupon.')
    discount_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=50,
        help_text='Percent off for new subscribers (0-100). Affects coupons issued from now on.')
    validity_days = models.PositiveSmallIntegerField(
        default=30, help_text='Days the coupon stays valid after subscribing (last day inclusive).')
    min_order_amount = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text='Minimum merchandise subtotal. Empty = none.')
    max_discount_amount = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text='Cap on the discount (shipping excluded). Empty = none.')
    scope = models.CharField(
        max_length=10, choices=SCOPE_CHOICES, default='order',
        help_text='What the discount applies to. Shipping is never discounted.')
    stackable_with_bogo = models.BooleanField(
        default=False, help_text='NOT ACTIVE YET: coupons never combine with BOGO today.')
    code_prefix = models.CharField(
        max_length=12, default='WELCOME',
        help_text='2-12 upper-case letters/digits, e.g. WELCOME -> WELCOME-7K3M9PQX.')
    send_email = models.BooleanField(
        default=True, help_text='Email the code (with its expiry date) to the new subscriber.')
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return '订阅欢迎优惠券设置'

    def clean(self):
        from django.core.exceptions import ValidationError
        import re
        errors = {}
        if not (0 < (self.discount_percent or 0) <= 100):
            errors['discount_percent'] = '折扣百分比必须大于 0 且不超过 100'
        if not (1 <= (self.validity_days or 0) <= 365):
            errors['validity_days'] = '有效天数必须在 1–365 之间'
        for f in ('min_order_amount', 'max_discount_amount'):
            v = getattr(self, f)
            if v is not None and v < 0:
                errors[f] = '不能为负数'
        prefix = (self.code_prefix or '').strip().upper()
        if not re.fullmatch(r'[A-Z0-9]{2,12}', prefix):
            errors['code_prefix'] = '前缀只能是 2–12 位大写字母或数字'
        else:
            self.code_prefix = prefix
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.singleton_key = 1
        self.pk = self.pk or 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, created = cls.objects.get_or_create(pk=1, defaults={'singleton_key': 1})
        if created:
            obj.refresh_from_db()  # typed values (Decimal, ...) instead of Python defaults
        return obj

    class Meta:
        db_table = 'WelcomeCouponSettings'
        verbose_name = 'Welcome Coupon Settings'
        verbose_name_plural = 'Welcome Coupon Settings'
