"""Finer ticket permissions + the "Vendor User" role.

* `change_ticket_status` (working statuses) and `resolve_ticket` are copied to every group that already
  holds `change_ticket` / `close_ticket`, so existing behaviour is unchanged.
* `close_ticket` now means "may set Closed" only.
* New role "Vendor User": ticketing only, sees tickets assigned to the user's vendor, can comment, update
  progress and mark Resolved - but cannot close or reopen tickets, create tickets, assign or edit them.
* Support Staff may add categories (the ticket form lets them type a new category/subcategory).
"""
from django.db import migrations

VENDOR_USER = "Vendor User"
VENDOR_USER_PERMS = ["view_ticket", "change_ticket_status", "resolve_ticket", "add_ticketcomment",
                     "view_ticketattachment", "add_ticketattachment"]


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("tickets")
    app_config.models_module = True
    create_permissions(app_config, verbosity=0, apps=apps)
    app_config.models_module = None


def grant(apps, schema_editor):
    _ensure_permissions(apps)
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    perm = lambda code: Permission.objects.get(content_type__app_label="tickets", codename=code)
    for group in Group.objects.filter(permissions=perm("change_ticket")):
        group.permissions.add(perm("change_ticket_status"))
    for group in Group.objects.filter(permissions=perm("close_ticket")):
        group.permissions.add(perm("resolve_ticket"))
    support = Group.objects.filter(name="Support Staff").first()
    if support:
        support.permissions.add(perm("add_category"))
    vendor_user, _ = Group.objects.get_or_create(name=VENDOR_USER)
    vendor_user.permissions.add(*[perm(c) for c in VENDOR_USER_PERMS])


def revoke(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    Group.objects.filter(name=VENDOR_USER).delete()
    new = Permission.objects.filter(content_type__app_label="tickets", codename__in=["change_ticket_status", "resolve_ticket"])
    for group in Group.objects.all():
        group.permissions.remove(*new)
    support = Group.objects.filter(name="Support Staff").first()
    if support:
        support.permissions.remove(*Permission.objects.filter(content_type__app_label="tickets", codename="add_category"))


class Migration(migrations.Migration):
    dependencies = [
        ("tickets", "0004_ticket_status_permissions"),
        ("accounts", "0003_default_roles"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
