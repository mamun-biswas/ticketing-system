"""Custom roles (Dec 2026): the System Administrator role may create roles (`auth.add_group`).

Only the permission link is added; no roles or users change. Reversible.
"""
from django.db import migrations

ROLE = "System Administrator"
PERMISSION = ("auth", "add_group")


def _ensure_permissions(apps):
    """Permissions are normally created after migrate; create them now for the app we need."""
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("auth")
    app_config.models_module = True
    create_permissions(app_config, verbosity=0, apps=apps)
    app_config.models_module = None


def _permission(apps):
    Permission = apps.get_model("auth", "Permission")
    return Permission.objects.filter(content_type__app_label=PERMISSION[0], codename=PERMISSION[1]).first()


def grant(apps, schema_editor):
    _ensure_permissions(apps)
    perm = _permission(apps)
    group = apps.get_model("auth", "Group").objects.filter(name=ROLE).first()
    if perm and group:
        group.permissions.add(perm)


def revoke(apps, schema_editor):
    perm = _permission(apps)
    group = apps.get_model("auth", "Group").objects.filter(name=ROLE).first()
    if perm and group:
        group.permissions.remove(perm)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0005_requester_no_departments"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
