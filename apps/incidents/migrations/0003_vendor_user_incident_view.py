"""Vendor users may view incidents (owner request 14 Dec 2026).

"Vendor User" gets the read-only incident permissions `view_incident` and `view_incidentupdate` (the same as Vendor
Manager and Auditor). What they see stays limited in code to incidents of their own vendor
(`incidents.services.visible_incidents`, keyed on `User.vendor`); they get no permission to declare, work, assign,
resolve, close, link or post updates. Only permission links change; reversible.
"""
from django.db import migrations

VENDOR_USER = "Vendor User"
CODES = ["view_incident", "view_incidentupdate"]


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("incidents")
    app_config.models_module = True
    create_permissions(app_config, verbosity=0, apps=apps)
    app_config.models_module = None


def _perms(apps):
    Permission = apps.get_model("auth", "Permission")
    return list(Permission.objects.filter(content_type__app_label="incidents", codename__in=CODES))


def grant(apps, schema_editor):
    _ensure_permissions(apps)
    group = apps.get_model("auth", "Group").objects.filter(name=VENDOR_USER).first()
    if group:
        group.permissions.add(*_perms(apps))


def revoke(apps, schema_editor):
    group = apps.get_model("auth", "Group").objects.filter(name=VENDOR_USER).first()
    if group:
        group.permissions.remove(*_perms(apps))


class Migration(migrations.Migration):
    dependencies = [
        ("incidents", "0002_incident_roles"),
        ("tickets", "0005_vendor_user_role"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
