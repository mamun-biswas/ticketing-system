"""Seed a few generic knowledge categories (editable under Knowledge base -> KB categories). No organisational data."""
from django.db import migrations

CATEGORIES = {
    "Getting started": [],
    "Accounts & access": [],
    "Troubleshooting": ["Applications", "Network & connectivity", "Reports & printing"],
    "Vendor processes": [],
    "General": [],
}


def seed(apps, schema_editor):
    Category = apps.get_model("knowledge_base", "KBCategory")
    for name, subs in CATEGORIES.items():
        parent, _ = Category.objects.get_or_create(name=name, parent=None)
        for sub in subs:
            Category.objects.get_or_create(name=sub, parent=parent)


def unseed(apps, schema_editor):
    Category = apps.get_model("knowledge_base", "KBCategory")
    names = [s for subs in CATEGORIES.values() for s in subs]
    Category.objects.filter(parent__isnull=False, name__in=names, articles__isnull=True).delete()
    Category.objects.filter(parent__isnull=True, name__in=CATEGORIES.keys(), articles__isnull=True, children__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [("knowledge_base", "0001_initial")]
    operations = [migrations.RunPython(seed, unseed)]
