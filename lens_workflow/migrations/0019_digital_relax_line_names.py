"""Rename the two lens lines for the storefront (Leon 2026-12-17, relayed by Edward).

    premium   (Conant)    "Conant Lens" -> "Digital Relax Elite"
    economic  (OEM/Value) "Value Lens"  -> "Digital Relax Core"

Codes stay premium / economic. Only LensLine.display_name changes; the description is not touched. Orders already placed keep the names stored in
their price snapshot. Reverse restores the 0017 names."""
from django.db import migrations

NEW = {"premium": "Digital Relax Elite", "economic": "Digital Relax Core"}
OLD = {"premium": "Conant Lens", "economic": "Value Lens"}


def _set(names):
    def run(apps, schema_editor):
        LensLine = apps.get_model("lens_workflow", "LensLine")
        for code, name in names.items():
            LensLine.objects.filter(code=code).update(display_name=name)
    return run


class Migration(migrations.Migration):
    dependencies = [("lens_workflow", "0018_alter_lenspriceblock_tier")]
    operations = [migrations.RunPython(_set(NEW), _set(OLD))]
