from django.db import migrations, models


class Migration(migrations.Migration):
    """Additive and nullable (no defaults, no backfill, no index): safe to apply
    before the code that uses it is deployed. Existing rows stay NULL on purpose:
    NULL checkout version = legacy, which the cancellation policy protects."""

    dependencies = [
        ('Order', '0034_guest_cart_ref_bigint'),
    ]

    operations = [
        migrations.AddField(
            model_name='orderinfo',
            name='paypal_attempt_id',
            field=models.UUIDField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='orderinfo',
            name='paypal_attempt_started_at',
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='orderinfo',
            name='paypal_checkout_version',
            field=models.PositiveSmallIntegerField(blank=True, editable=False, null=True),
        ),
    ]
