"""Coatings & Add-ons step: LensCoating.kind, SHIELDCOAT / ANTIFOG_CLOTH rows,
corrected Water-/Oil-Resistant prices (Leon + Edward 2026-12-17).

Seeds with update_or_create. The reverse is a no-op so later admin edits are
never undone. Blue Light, price sheets, orders and snapshots are untouched."""
from decimal import Decimal

from django.db import migrations, models
from django.utils import timezone

SHIELD = ("Our all-in-one lens coating bundle: premium anti-reflective treatment to cut "
          "distracting glare, built-in UV protection, and a durable scratch-resistant top "
          "coat for everyday wear.")

ADDONS = [
    ("SHIELDCOAT", "ShieldCoat Protection Package", SHIELD, "9.95", "coating", "", 130),
    ("HYDROPHOBIC", "Water-Resistant Coating",
     "Sheds rain and moisture for clearer vision and easier everyday lens wiping.",
     "4.95", "coating", "OLEO_HYDRO", 140),
    ("OLEOPHOBIC", "Oil-Resistant Coating",
     "Fights fingerprints, skin oils and dust, and also sheds water and rain. "
     "Includes water resistance.", "9.95", "coating", "OLEO_HYDRO", 150),
    ("ANTIFOG_CLOTH", "Anti-Fog Lens Cloth",
     "A reusable dry-wipe cloth that helps keep lenses clear during temperature "
     "changes. An accessory, not a lens coating.", "7.95", "accessory", "", 160),
]
INCLUDED = [
    ("ANTI_SCRATCH", "Anti-scratch", 100), ("ANTI_GLARE", "Anti-glare", 110),
    ("UV_PROTECTION", "UV Protection", 120),
]


def seed(apps, schema_editor):
    C = apps.get_model("lens_workflow", "LensCoating")
    now = timezone.now()
    for code, label, order in INCLUDED:
        row = C.objects.filter(code=code).first()
        if row is None:
            C.objects.create(code=code, label=label, price=Decimal("0"), is_included=True,
                             sort_order=order, is_active=True)
        else:
            C.objects.filter(pk=row.pk).update(price=Decimal("0"), is_included=True,
                                               is_active=True, updated_at=now)
    for code, label, desc, price, kind, group, order in ADDONS:
        C.objects.update_or_create(code=code, defaults=dict(
            label=label, description=desc, price=Decimal(price), kind=kind,
            exclusive_group=group, is_included=False, is_active=True,
            is_recommended=False, sort_order=order))


class Migration(migrations.Migration):
    dependencies = [("lens_workflow", "0021_premium_line_description_empty")]
    operations = [
        migrations.AddField("lenscoating", "kind", models.CharField(
            choices=[("coating", "Coating"), ("accessory", "Accessory (not a coating)")],
            default="coating", max_length=16)),
        migrations.AlterField("lenscoating", "code", models.CharField(
            choices=[("ANTI_SCRATCH", "Anti-scratch"), ("ANTI_GLARE", "Anti-glare"),
                     ("UV_PROTECTION", "UV Protection"),
                     ("BLUE_LIGHT_FILTERING", "Blue Light Filtering"),
                     ("OLEOPHOBIC", "Oleophobic"), ("HYDROPHOBIC", "Hydrophobic"),
                     ("SHIELDCOAT", "ShieldCoat Protection Package"),
                     ("ANTIFOG_CLOTH", "Anti-Fog Lens Cloth")],
            max_length=50, unique=True)),
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
