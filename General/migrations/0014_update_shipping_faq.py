from django.db import migrations

OLD_CONTENT = (
    "Priority Shipping is free on orders of $59.00 or more with fewer than "
    "3 pairs of glasses. Otherwise Priority Shipping is $8.95.\n\n"
    "UPS is $24.95 and is available for addresses in Canada only. "
    "Orders to the United States ship by Priority Shipping."
)
NEW_CONTENT = (
    "Priority Shipping and UPS are both free on orders of $69.00 or more "
    "with fewer than 3 pairs of glasses. Otherwise Priority Shipping is $8.95 "
    "and UPS is $24.95.\n\n"
    "UPS is available for addresses in Canada only. "
    "Orders to the United States ship by Priority Shipping."
)


def update_faq(apps, schema_editor):
    FAQ = apps.get_model("General", "FAQ")
    FAQ.objects.filter(title="How much is shipping?", content=OLD_CONTENT).update(
        content=NEW_CONTENT
    )


def reverse_faq(apps, schema_editor):
    FAQ = apps.get_model("General", "FAQ")
    FAQ.objects.filter(title="How much is shipping?", content=NEW_CONTENT).update(
        content=OLD_CONTENT
    )


class Migration(migrations.Migration):

    dependencies = [
        ("General", "0013_seed_launch_faqs"),
    ]

    operations = [
        migrations.RunPython(update_faq, reverse_faq),
    ]
