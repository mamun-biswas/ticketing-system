"""Review L4: the Requester role no longer sees the department list (names, codes, user counts).

Support Staff, Vendor Manager, Ticket Manager, Auditor and System Administrator keep `accounts.view_department`.
Only the permission link is removed; no departments or users change. Reversible.
"""
from django.db import migrations

ROLE = "Requester"
PERMISSION = ("accounts", "view_department")


def _permission(apps):
    Permission = apps.get_model("auth", "Permission")
    return Permission.objects.filter(content_type__app_label=PERMISSION[0], codename=PERMISSION[1]).first()


def remove(apps, schema_editor):
    perm = _permission(apps)
    group = apps.get_model("auth", "Group").objects.filter(name=ROLE).first()
    if perm and group:
        group.permissions.remove(perm)


def restore(apps, schema_editor):
    perm = _permission(apps)
    group = apps.get_model("auth", "Group").objects.filter(name=ROLE).first()
    if perm and group:
        group.permissions.add(perm)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0004_user_vendor"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]
    operations = [migrations.RunPython(remove, restore)]
