"""Custom roles can be edited and deleted (Dec 2026): System Administrator gets `auth.change_group` and
`auth.delete_group`. The views refuse default roles; only the permission links are added. Reversible.
"""
from django.db import migrations

ROLE = "System Administrator"
PERMISSIONS = [("auth", "change_group"), ("auth", "delete_group")]


def _ensure_permissions(apps):
    """Permissions are normally created after migrate; create them now for the app we need."""
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("auth")
    app_config.models_module = True
    create_permissions(app_config, verbosity=0, apps=apps)
    app_config.models_module = None


def _permissions(apps):
    Permission = apps.get_model("auth", "Permission")
    return [p for p in (Permission.objects.filter(content_type__app_label=a, codename=c).first() for a, c in PERMISSIONS) if p]


def grant(apps, schema_editor):
    _ensure_permissions(apps)
    group = apps.get_model("auth", "Group").objects.filter(name=ROLE).first()
    if group:
        group.permissions.add(*_permissions(apps))


def revoke(apps, schema_editor):
    group = apps.get_model("auth", "Group").objects.filter(name=ROLE).first()
    if group:
        group.permissions.remove(*_permissions(apps))


class Migration(migrations.Migration):
    dependencies = [("accounts", "0006_role_create_permission")]
    operations = [migrations.RunPython(grant, revoke)]
