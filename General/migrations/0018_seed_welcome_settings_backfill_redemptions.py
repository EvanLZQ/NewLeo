"""Data migration (additive only).

* Seeds the WelcomeCouponSettings singleton with the agreed defaults
  (50 %, 30 days, whole order, not stackable, one use per subscriber).
* Backfills the CouponRedemption ledger from orders that are already PAID and
  carry a coupon, so a usage limit an admin sets later counts past use. This is
  one INSERT per such order (a handful of rows) and changes no existing row.
  Existing coupons keep NULL limits, so this has no effect on behaviour today.
* Newsletter subscribers are NOT backfilled with coupons.
"""
from django.db import migrations


def seed_and_backfill(apps, schema_editor):
    Settings = apps.get_model('General', 'WelcomeCouponSettings')
    Settings.objects.get_or_create(pk=1, defaults={'singleton_key': 1})

    Order = apps.get_model('Order', 'OrderInfo')
    Redemption = apps.get_model('General', 'CouponRedemption')
    paid = (Order.objects.filter(payment_status='PAID', coupon_used__isnull=False)
            .exclude(coupon_redemption__isnull=False))
    rows = [
        Redemption(
            coupon_id=o.coupon_used_id,
            order_id=o.pk,
            email=(o.email or '').strip().lower(),
            customer_id=o.customer_id,
            discount_amount=o.discount or 0,
        )
        for o in paid.iterator()
    ]
    Redemption.objects.bulk_create(rows, batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ('General', '0017_coupon_rules_welcome_settings'),
        ('Order', '0031_order_number_unique_wider_amounts'),
    ]

    operations = [
        migrations.RunPython(seed_and_backfill, migrations.RunPython.noop),
    ]
