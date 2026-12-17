from django.db import migrations, models


class Migration(migrations.Migration):
    """ShoppingCart.id is a BigAutoField; the reference must hold any of its ids."""

    dependencies = [
        ('Order', '0033_orderinfo_guest_cart_ref'),
    ]

    operations = [
        migrations.AlterField(
            model_name='orderinfo',
            name='guest_cart_ref',
            field=models.PositiveBigIntegerField(blank=True, db_index=True, editable=False, null=True),
        ),
    ]
