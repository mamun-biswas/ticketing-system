"""Grant vendor permissions to roles. Nobody is granted delete permissions (records are deactivated)."""
from django.db import migrations

MODELS = ["vendor", "vendorcontact", "vendorservice", "vendorcontract", "vendordocument"]
VIEW = [f"vendors.view_{m}" for m in MODELS]
MANAGE = [f"vendors.{a}_{m}" for m in MODELS for a in ("view", "add", "change")]
CONF = "vendors.view_confidential_document"

ROLE_PERMISSIONS = {
    "System Administrator": MANAGE + [CONF],
    "Vendor Manager": MANAGE + [CONF],
    "Auditor": VIEW + [CONF],
    "Ticket Manager": ["vendors.view_vendor", "vendors.view_vendorcontact", "vendors.view_vendorservice"],
    "Support Staff": ["vendors.view_vendor", "vendors.view_vendorcontact", "vendors.view_vendorservice"],
}


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("vendors")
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
    perms = Permission.objects.filter(content_type__app_label="vendors")
    for role in ROLE_PERMISSIONS:
        group = Group.objects.filter(name=role).first()
        if group:
            group.permissions.remove(*perms)


class Migration(migrations.Migration):
    dependencies = [
        ("vendors", "0001_initial"),
        ("accounts", "0003_default_roles"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
