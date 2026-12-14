"""Ticket approval roles (owner request, Dec 2026).

* "Vendor User" may now create tickets (`add_ticket`); their tickets start as "Awaiting approval".
* "System Administrator" and "Ticket Manager" get `approve_ticket` (approve or reject those tickets).
Only permission links change; reversible.
"""
from django.db import migrations

APPROVERS = ["System Administrator", "Ticket Manager"]
VENDOR_USER = "Vendor User"


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("tickets")
    app_config.models_module = True
    create_permissions(app_config, verbosity=0, apps=apps)
    app_config.models_module = None


def _perm(apps, code):
    Permission = apps.get_model("auth", "Permission")
    return Permission.objects.get(content_type__app_label="tickets", codename=code)


def grant(apps, schema_editor):
    _ensure_permissions(apps)
    Group = apps.get_model("auth", "Group")
    for group in Group.objects.filter(name__in=APPROVERS):
        group.permissions.add(_perm(apps, "approve_ticket"))
    vendor_user = Group.objects.filter(name=VENDOR_USER).first()
    if vendor_user:
        vendor_user.permissions.add(_perm(apps, "add_ticket"))


def revoke(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    for group in Group.objects.filter(name__in=APPROVERS):
        group.permissions.remove(_perm(apps, "approve_ticket"))
    vendor_user = Group.objects.filter(name=VENDOR_USER).first()
    if vendor_user:
        vendor_user.permissions.remove(_perm(apps, "add_ticket"))


class Migration(migrations.Migration):
    dependencies = [
        ("tickets", "0006_ticket_approval"),
        ("tickets", "0005_vendor_user_role"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
