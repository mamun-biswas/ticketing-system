"""Create the default roles (Groups) and assign Phase 1 permissions.

Later phases add permissions to these roles in their own data migrations.
"""
from django.db import migrations

ACCOUNTS_ALL = [
    "accounts.view_user", "accounts.add_user", "accounts.change_user",
    "accounts.assign_user_roles", "accounts.reset_user_password",
    "accounts.view_department", "accounts.add_department", "accounts.change_department",
    "auth.view_group",
]

ROLES = {
    "System Administrator": ACCOUNTS_ALL,
    "Ticket Manager": ["accounts.view_user", "accounts.view_department"],
    "Support Staff": ["accounts.view_department"],
    "Vendor Manager": ["accounts.view_department"],
    "Requester": ["accounts.view_department"],
    "Auditor": ["accounts.view_user", "accounts.view_department", "auth.view_group"],
}


def _ensure_permissions(apps):
    """Permissions are normally created after migrate; create them now for the apps we need."""
    from django.contrib.auth.management import create_permissions

    for label in ("auth", "accounts"):
        app_config = apps.get_app_config(label)
        app_config.models_module = True
        create_permissions(app_config, verbosity=0, apps=apps)
        app_config.models_module = None


def create_roles(apps, schema_editor):
    _ensure_permissions(apps)
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    for name, perm_names in ROLES.items():
        group, _ = Group.objects.get_or_create(name=name)
        perms = []
        for full in perm_names:
            app_label, codename = full.split(".")
            perms.append(Permission.objects.get(content_type__app_label=app_label, codename=codename))
        group.permissions.add(*perms)


def remove_roles(apps, schema_editor):
    apps.get_model("auth", "Group").objects.filter(name__in=ROLES.keys()).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0002_user_profile_department"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]
    operations = [migrations.RunPython(create_roles, remove_roles)]
