"""Elite card: no description (Leon 2026-12-17 "不写了").

Sets the premium LensLine description to "" only while it still equals the
0017 Conant text; a description an admin changed is left alone. The reverse
is a no-op: it cannot tell a description this migration cleared from one an
admin cleared on purpose, so restoring the text would overwrite that choice.
updated_at is set by hand because QuerySet.update() skips auto_now and the
catalog cache is keyed on it."""
from django.db import migrations
from django.utils import timezone

OLD = ("Conant® branded lenses feature premium hard multi-coating, strict quality checks "
       "and more reliable optical performance for long-term use.")


def _clear(apps, schema_editor):
    apps.get_model("lens_workflow", "LensLine").objects.filter(
        code="premium", description=OLD).update(description="", updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("lens_workflow", "0020_digital_relax_choice_labels")]
    operations = [migrations.RunPython(_clear, migrations.RunPython.noop)]
