"""Seed a few generic ticket categories (editable under Administration -> Ticket categories). No organisational data."""
from django.db import migrations

CATEGORIES = {
    "Software issue": ["Bug / error", "Performance", "Data correction", "Report / output"],
    "Access request": ["New user ID", "Change of access", "Password / account lock"],
    "Hardware": [],
    "Network": [],
    "Vendor issue": ["Delivery delay", "Contract / commercial query", "Change request"],
    "General enquiry": [],
}


def seed(apps, schema_editor):
    Category = apps.get_model("tickets", "Category")
    for name, subs in CATEGORIES.items():
        parent, _ = Category.objects.get_or_create(name=name, parent=None)
        for sub in subs:
            Category.objects.get_or_create(name=sub, parent=parent)


def unseed(apps, schema_editor):
    Category = apps.get_model("tickets", "Category")
    Category.objects.filter(parent__isnull=False, tickets__isnull=True, subcategory_tickets__isnull=True,
                            parent__name__in=CATEGORIES.keys(), name__in=[s for v in CATEGORIES.values() for s in v]).delete()
    Category.objects.filter(parent__isnull=True, name__in=CATEGORIES.keys(), tickets__isnull=True,
                            children__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [("tickets", "0001_initial")]
    operations = [migrations.RunPython(seed, unseed)]
