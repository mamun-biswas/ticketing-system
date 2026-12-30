"""Vendor users may post updates on the timeline of their vendor's incidents (owner request 29 Dec 2026).

"Vendor User" gets `add_incidentupdate` in addition to the read permissions of 0003. Which incidents they reach stays
limited in code to incidents assigned to their own vendor (`incidents.services.visible_incidents` and `add_update`);
they still cannot declare, edit, assign, change the status, document, link, close or reopen. Only a permission link
changes; reversible. Custom roles are not touched (an administrator chooses their permissions).
"""
from django.db import migrations

VENDOR_USER = "Vendor User"
CODES = ["add_incidentupdate"]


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
    dependencies = [("incidents", "0003_vendor_user_incident_view")]
    operations = [migrations.RunPython(grant, revoke)]
