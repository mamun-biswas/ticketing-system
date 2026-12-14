"""Grant report permissions to roles.

System Administrator, Ticket Manager, Auditor: every report and export.
Vendor Manager: vendor performance report and export.
Support Staff, Requester, Vendor User: no reports (they keep the personal dashboard).
"""
from django.db import migrations

ALL = ["view_ticket_reports", "view_vendor_reports", "view_sla_reports", "export_reports"]
ROLE_PERMISSIONS = {
    "System Administrator": ALL,
    "Ticket Manager": ALL,
    "Auditor": ALL,
    "Vendor Manager": ["view_vendor_reports", "export_reports"],
}


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("reports")
    app_config.models_module = True
    create_permissions(app_config, verbosity=0, apps=apps)
    app_config.models_module = None


def grant(apps, schema_editor):
    _ensure_permissions(apps)
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    for role, codenames in ROLE_PERMISSIONS.items():
        group = Group.objects.filter(name=role).first()
        if group is None:
            continue
        for code in codenames:
            group.permissions.add(Permission.objects.get(content_type__app_label="reports", codename=code))


def revoke(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    perms = Permission.objects.filter(content_type__app_label="reports")
    for role in ROLE_PERMISSIONS:
        group = Group.objects.filter(name=role).first()
        if group:
            group.permissions.remove(*perms)


class Migration(migrations.Migration):
    dependencies = [
        ("reports", "0001_initial"),
        ("accounts", "0003_default_roles"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
