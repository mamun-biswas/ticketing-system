"""Grant ticket permissions to roles. Nobody receives delete permissions (tickets are closed, never deleted)."""
from django.db import migrations

STAFF = [
    "tickets.view_ticket", "tickets.add_ticket", "tickets.change_ticket", "tickets.assign_ticket",
    "tickets.close_ticket", "tickets.reopen_ticket", "tickets.view_all_tickets", "tickets.create_ticket_for_others",
    "tickets.view_internal_note", "tickets.add_internal_note", "tickets.add_ticketcomment",
    "tickets.view_ticketattachment", "tickets.add_ticketattachment",
    "tickets.view_category", "tickets.add_category", "tickets.change_category",
]
SUPPORT = [p for p in STAFF if p not in ("tickets.assign_ticket", "tickets.add_category", "tickets.change_category")]
READ_ONLY = ["tickets.view_ticket", "tickets.view_all_tickets", "tickets.view_ticketattachment", "tickets.view_category"]

ROLE_PERMISSIONS = {
    "System Administrator": STAFF,
    "Ticket Manager": STAFF,
    "Support Staff": SUPPORT,
    "Vendor Manager": READ_ONLY,
    "Auditor": READ_ONLY + ["tickets.view_internal_note"],
    "Requester": ["tickets.view_ticket", "tickets.add_ticket", "tickets.close_ticket", "tickets.reopen_ticket",
                  "tickets.add_ticketcomment", "tickets.view_ticketattachment", "tickets.add_ticketattachment"],
}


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
    for role, names in ROLE_PERMISSIONS.items():
        group = Group.objects.get(name=role)
        for full in names:
            app_label, codename = full.split(".")
            group.permissions.add(Permission.objects.get(content_type__app_label=app_label, codename=codename))


def revoke(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    perms = Permission.objects.filter(content_type__app_label="tickets")
    for role in ROLE_PERMISSIONS:
        group = Group.objects.filter(name=role).first()
        if group:
            group.permissions.remove(*perms)


class Migration(migrations.Migration):
    dependencies = [
        ("tickets", "0002_default_categories"),
        ("accounts", "0003_default_roles"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
