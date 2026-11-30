"""Seed the two product lines of the v3 price files and the settings row.

Sheet names follow the boss's 2026-11-29 files ("Economic Final",
"Premium Final"); display names follow the boss deck (slides 14-18:
"Value Lens" / "Conant Lens") and order (Conant first). update_or_create so a database that ran an
earlier draft of this migration gets the same values; nothing is deleted.
Reverse is a no-op (rows are left in place; dropping the tables is
0016's reverse)."""
from django.db import migrations

LINES = [
    ("economic", "Value Lens", "Economic Final", 20,
     "Great-value lenses with hard multi-coating."),
    ("premium", "Conant Lens", "Premium Final", 10,
     "Conant® branded lenses feature premium hard multi-coating, strict quality checks "
     "and more reliable optical performance for long-term use."),
]


def seed(apps, schema_editor):
    LensLine = apps.get_model("lens_workflow", "LensLine")
    Settings = apps.get_model("lens_workflow", "LensPricingSettings")
    for code, name, sheet, sort, desc in LINES:
        LensLine.objects.update_or_create(
            code=code, defaults=dict(display_name=name, sheet_name=sheet,
                                     sort_order=sort, description=desc))
    Settings.objects.get_or_create(pk=1)


class Migration(migrations.Migration):
    dependencies = [("lens_workflow", "0016_pricing_v2_models")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
