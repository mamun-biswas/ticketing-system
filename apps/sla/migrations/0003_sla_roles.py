"""Grant SLA permissions to roles. Nobody receives delete permissions.

Managers (System Administrator, Ticket Manager): configure policies, calendars, escalation rules; run the check.
Auditor, Vendor Manager: read-only configuration. Support Staff, Vendor User: see the SLA panel on tickets.
Requester: no SLA information.
"""
from django.db import migrations

CONFIG = [f"sla.{a}_{m}" for m in ("slapolicy", "slacalendar", "escalationrule") for a in ("view", "add", "change")]
VIEW_CONFIG = ["sla.view_slapolicy", "sla.view_slacalendar", "sla.view_escalationrule"]
PANEL = ["sla.view_ticketsla"]

ROLE_PERMISSIONS = {
    "System Administrator": CONFIG + PANEL + ["sla.run_sla_check"],
    "Ticket Manager": CONFIG + PANEL + ["sla.run_sla_check"],
    "Auditor": VIEW_CONFIG + PANEL,
    "Vendor Manager": VIEW_CONFIG + PANEL,
    "Support Staff": PANEL,
    "Vendor User": PANEL,
}


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("sla")
    app_config.models_module = True
    create_permissions(app_config, verbosity=0, apps=apps)
    app_config.models_module = None


def grant(apps, schema_editor):
    _ensure_permissions(apps)
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    for role, names in ROLE_PERMISSIONS.items():
        group = Group.objects.filter(name=role).first()
        if group is None:
            continue
        for full in names:
            app_label, codename = full.split(".")
            group.permissions.add(Permission.objects.get(content_type__app_label=app_label, codename=codename))


def revoke(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    perms = Permission.objects.filter(content_type__app_label="sla")
    for role in ROLE_PERMISSIONS:
        group = Group.objects.filter(name=role).first()
        if group:
            group.permissions.remove(*perms)


class Migration(migrations.Migration):
    dependencies = [
        ("sla", "0002_default_policies"),
        ("accounts", "0003_default_roles"),
        ("tickets", "0005_vendor_user_role"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
