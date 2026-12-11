# Four FAQs from the Dec 8 2026 review. Idempotent: an existing row with the
# same question (case/whitespace/trailing "?" ignored) is updated in place
# instead of duplicated; every other FAQ (including admin edits) is untouched.
# Shipping answer matches the live rule in Order/service/order_service.py
# (free at $69+ with fewer than 3 pairs, i.e. up to 2 pairs).

from django.db import migrations

# (sort_order, title, content)
DEC8_FAQS = [
    (
        70,
        "Do I need a valid prescription to order?",
        "Yes. All prescription lenses require an up-to-date valid prescription "
        "from a licensed eye care provider.",
    ),
    (
        80,
        "What is the Digital Relax lens for?",
        "Digital Relax lenses are engineered to reduce visual fatigue during "
        "extended near-screen use, to deliver more comfortable viewing. They "
        "are not a medical treatment.",
    ),
    (
        90,
        "What is your return policy?",
        "We offer a 30-Day Wear Test. If you are not satisfied with your "
        "glasses within 30 days of delivery, you may return them. Terms apply.",
    ),
    (
        100,
        "Do you ship across the United States?",
        "Yes, we offer free standard shipping to all US addresses on orders of "
        "$69+ (up to 2 pairs).",
    ),
]


def _key(title):
    return (title or "").strip().rstrip("?").strip().lower()


def add_faqs(apps, schema_editor):
    FAQ = apps.get_model("General", "FAQ")
    existing = {}
    for row in FAQ.objects.order_by("id"):
        existing.setdefault(_key(row.title), row)
    for sort_order, title, content in DEC8_FAQS:
        row = existing.get(_key(title))
        if row is None:
            FAQ.objects.create(title=title, content=content, sort_order=sort_order)
        elif row.content != content:
            row.content = content
            row.save(update_fields=["content", "updated_at"])


def remove_faqs(apps, schema_editor):
    # Only rows exactly as this migration created them (title, answer and
    # sort_order). A pre-existing row that was updated in place keeps its
    # original sort_order, so it is left alone (its old answer is not kept).
    FAQ = apps.get_model("General", "FAQ")
    for sort_order, title, content in DEC8_FAQS:
        FAQ.objects.filter(
            title=title, content=content, sort_order=sort_order
        ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("General", "0015_contentcard"),
    ]

    operations = [
        migrations.RunPython(add_faqs, remove_faqs),
    ]
