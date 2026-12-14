"""Grant audit-viewing permissions to roles (System Administrator and Auditor only)."""
from django.db import migrations

ROLE_PERMISSIONS = {
    "System Administrator": ["audit_logs.view_auditlog", "audit_logs.view_loginhistory"],
    "Auditor": ["audit_logs.view_auditlog", "audit_logs.view_loginhistory"],
}


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("audit_logs")
    app_config.models_module = True
    create_permissions(app_config, verbosity=0, apps=apps)
    app_config.models_module = None


def grant(apps, schema_editor):
    _ensure_permissions(apps)
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    for role, perm_names in ROLE_PERMISSIONS.items():
        group = Group.objects.get(name=role)
        for full in perm_names:
            app_label, codename = full.split(".")
            group.permissions.add(Permission.objects.get(content_type__app_label=app_label, codename=codename))


def revoke(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    perms = Permission.objects.filter(content_type__app_label="audit_logs")
    for role in ROLE_PERMISSIONS:
        group = Group.objects.filter(name=role).first()
        if group:
            group.permissions.remove(*perms)


class Migration(migrations.Migration):
    dependencies = [
        ("audit_logs", "0001_initial"),
        ("accounts", "0003_default_roles"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
