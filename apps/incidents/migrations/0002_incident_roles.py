"""Grant incident permissions to roles. Nobody receives delete permissions.

System Administrator, Ticket Manager: everything. Support Staff: declare, work, resolve, document, link tickets, post updates
(not assign others, not close/reopen). Vendor Manager, Auditor: read-only. Requester and Vendor User: no incident access.
"""
from django.db import migrations

ALL = ["view_incident", "add_incident", "change_incident", "assign_incident", "resolve_incident", "close_incident",
       "reopen_incident", "link_ticket", "add_incidentupdate", "view_incidentupdate"]
SUPPORT = ["view_incident", "add_incident", "change_incident", "resolve_incident", "link_ticket", "add_incidentupdate", "view_incidentupdate"]
READ = ["view_incident", "view_incidentupdate"]

ROLE_PERMISSIONS = {
    "System Administrator": ALL, "Ticket Manager": ALL, "Support Staff": SUPPORT,
    "Vendor Manager": READ, "Auditor": READ,
}


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("incidents")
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
            group.permissions.add(Permission.objects.get(content_type__app_label="incidents", codename=code))


def revoke(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    perms = Permission.objects.filter(content_type__app_label="incidents")
    for role in ROLE_PERMISSIONS:
        group = Group.objects.filter(name=role).first()
        if group:
            group.permissions.remove(*perms)


class Migration(migrations.Migration):
    dependencies = [
        ("incidents", "0001_initial"),
        ("accounts", "0003_default_roles"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
