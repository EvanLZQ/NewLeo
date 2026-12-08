from django.db import migrations, models
from django.db.models import F


def mark_existing_published(apps, schema_editor):
    BlogInfo = apps.get_model('Blog', 'BlogInfo')
    BlogInfo.objects.update(is_published=True, published_at=F('created_at'))


def reverse_mark(apps, schema_editor):
    BlogInfo = apps.get_model('Blog', 'BlogInfo')
    BlogInfo.objects.update(is_published=False, published_at=None)


class Migration(migrations.Migration):

    dependencies = [
        ('Blog', '0005_strip_legacy_brief_html'),
    ]

    operations = [
        migrations.AddField(
            model_name='bloginfo',
            name='is_published',
            field=models.BooleanField(default=False, db_index=True),
        ),
        migrations.AddField(
            model_name='bloginfo',
            name='published_at',
            field=models.DateTimeField(null=True, blank=True, db_index=True),
        ),
        migrations.RunPython(mark_existing_published, reverse_code=reverse_mark),
    ]
