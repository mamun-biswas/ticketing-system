"""Vendor users may write knowledge-base drafts and link articles to their tickets (owner request, Dec 2026).

"Vendor User" gets `add_kbarticle` and `link_article`. The service layer limits them to editing their own drafts,
submitting them for review (never publishing) and unlinking only links they made. Only permission links change;
reversible.
"""
from django.db import migrations

VENDOR_USER = "Vendor User"
CODES = ["add_kbarticle", "link_article"]


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("knowledge_base")
    app_config.models_module = True
    create_permissions(app_config, verbosity=0, apps=apps)
    app_config.models_module = None


def _perms(apps):
    Permission = apps.get_model("auth", "Permission")
    return list(Permission.objects.filter(content_type__app_label="knowledge_base", codename__in=CODES))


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
    dependencies = [
        ("knowledge_base", "0003_kb_roles"),
        ("tickets", "0005_vendor_user_role"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
