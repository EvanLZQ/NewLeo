"""Coatings & Add-ons step (Leon + Edward 2026-12-17).

Adds LensCoating.kind and the v2-only addon_label / addon_description /
addon_price. Legacy rows (label, description, price) are NEVER modified, so
legacy v1 carts and old order breakdowns keep their prices. The v2 step reads
the addon_* values (falling back to the legacy ones when blank).

Data: sets addon_* on HYDROPHOBIC / OLEOPHOBIC (new columns, so nothing is
overwritten); creates the SHIELDCOAT and ANTIFOG_CLOTH rows and any missing
included-coating row only when absent. Existing rows are otherwise untouched.
Existing SHIELDCOAT / ANTIFOG_CLOTH rows only get their kind, so classification
is right; prices, text and is_active (an admin may have disabled the row) are kept.
Reverse: data no-op (no row is deleted or deactivated; only the columns go).
ROLLBACK NOTE: after rolling this back together with the code, the ShieldCoat and
Anti-Fog Cloth rows stay active and the pre-feature legacy workflow would list
them. Deleting rows is unsafe (carts/orders may reference them), so deactivate
them manually if needed:
  LensCoating.objects.filter(code__in=["SHIELDCOAT", "ANTIFOG_CLOTH"]).update(is_active=False)
The legacy flow excludes SHIELDCOAT / ANTIFOG_CLOTH by code, not by kind."""
from decimal import Decimal

from django.db import migrations, models
from django.utils import timezone

SHIELD = ("Our all-in-one lens coating bundle: premium anti-reflective treatment to cut "
          "distracting glare, built-in UV protection, and a durable scratch-resistant top "
          "coat for everyday wear.")

ADDON_OVERLAY = {
    "HYDROPHOBIC": dict(
        addon_label="Water-Resistant Coating", addon_price=Decimal("4.95"),
        addon_description="Sheds rain and moisture for clearer vision and easier everyday lens wiping."),
    "OLEOPHOBIC": dict(
        addon_label="Oil-Resistant Coating", addon_price=Decimal("9.95"),
        addon_description="Fights fingerprints, skin oils and dust, and also sheds water and rain. "
                          "Includes water resistance."),
}
# Legacy values, only used if a legacy row is missing entirely.
LEGACY_IF_MISSING = {
    "OLEOPHOBIC": dict(label="Oleophobic", price=Decimal("4.95"), exclusive_group="OLEO_HYDRO",
                       description="Repels oil and fingerprints \u2014 smudges wipe off more easily.",
                       sort_order=110),
    "HYDROPHOBIC": dict(label="Hydrophobic", price=Decimal("9.95"), exclusive_group="OLEO_HYDRO",
                        description="Repels water, fingerprints, and oil \u2014 includes Oleophobic's benefit.",
                        sort_order=120),
}
NEW_ROWS = [
    ("SHIELDCOAT", "ShieldCoat Protection Package", SHIELD, "9.95", "coating", 130),
    ("ANTIFOG_CLOTH", "Anti-Fog Lens Cloth",
     "A reusable dry-wipe cloth that helps keep lenses clear during temperature "
     "changes. An accessory, not a lens coating.", "7.95", "accessory", 160),
]
INCLUDED = [
    ("ANTI_SCRATCH", "Anti-scratch", 100), ("ANTI_GLARE", "Anti-glare", 110),
    ("UV_PROTECTION", "UV Protection", 120),
]


def seed(apps, schema_editor):
    C = apps.get_model("lens_workflow", "LensCoating")
    for code, label, order in INCLUDED:
        if not C.objects.filter(code=code).exists():
            C.objects.create(code=code, label=label, price=Decimal("0"), is_included=True,
                             sort_order=order, is_active=True)
    for code, overlay in ADDON_OVERLAY.items():
        row = C.objects.filter(code=code).first()
        if row is None:
            row = C.objects.create(code=code, is_active=True, **LEGACY_IF_MISSING[code])
        for k, v in overlay.items():
            setattr(row, k, v)
        row.save(update_fields=list(overlay) + ["updated_at"])
    for code, label, desc, price, kind, order in NEW_ROWS:
        row = C.objects.filter(code=code).first()
        if row is None:
            C.objects.create(code=code, label=label, description=desc, price=Decimal(price),
                             kind=kind, sort_order=order, is_active=True)
        else:
            row.kind = kind
            row.save(update_fields=["kind", "updated_at"])


def unseed(apps, schema_editor):
    """Data no-op on purpose: never delete or deactivate catalog rows."""


class Migration(migrations.Migration):
    dependencies = [("lens_workflow", "0021_premium_line_description_empty")]
    operations = [
        migrations.AddField("lenscoating", "addon_label",
                            models.CharField(blank=True, default="", max_length=100)),
        migrations.AddField("lenscoating", "addon_description",
                            models.TextField(blank=True, default="")),
        migrations.AddField("lenscoating", "addon_price", models.DecimalField(
            blank=True, decimal_places=2, max_digits=8, null=True,
            help_text="Price in the v2 Coatings & Add-ons step. Empty = use Price.")),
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
        migrations.RunPython(seed, unseed),
    ]
