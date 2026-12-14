"""Grant knowledge-base permissions to roles. Nobody receives delete permissions.

System Administrator, Ticket Manager: everything (write, edit any, publish, categories).
Support Staff: write articles (drafts, submit for review), read staff articles, link articles to tickets, vote.
Vendor Manager: read staff articles, vote. Auditor: read everything incl. drafts.
Requester and Vendor User: read published articles marked "All signed-in users", and vote.
"""
from django.db import migrations

MANAGER = ["view_kbarticle", "add_kbarticle", "change_kbarticle", "publish_kbarticle", "view_internal_article",
           "view_unpublished_article", "link_article", "add_kbvote", "view_kbcategory", "add_kbcategory", "change_kbcategory",
           "view_kbarticlerevision"]
ROLE_PERMISSIONS = {
    "System Administrator": MANAGER,
    "Ticket Manager": MANAGER,
    "Support Staff": ["view_kbarticle", "add_kbarticle", "view_internal_article", "link_article", "add_kbvote", "view_kbcategory"],
    "Vendor Manager": ["view_kbarticle", "view_internal_article", "add_kbvote", "view_kbcategory"],
    "Auditor": ["view_kbarticle", "view_internal_article", "view_unpublished_article", "view_kbcategory", "view_kbarticlerevision"],
    "Requester": ["view_kbarticle", "add_kbvote"],
    "Vendor User": ["view_kbarticle", "add_kbvote"],
}


def _ensure_permissions(apps):
    from django.contrib.auth.management import create_permissions

    app_config = apps.get_app_config("knowledge_base")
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
            group.permissions.add(Permission.objects.get(content_type__app_label="knowledge_base", codename=code))


def revoke(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    perms = Permission.objects.filter(content_type__app_label="knowledge_base")
    for role in ROLE_PERMISSIONS:
        group = Group.objects.filter(name=role).first()
        if group:
            group.permissions.remove(*perms)


class Migration(migrations.Migration):
    dependencies = [
        ("knowledge_base", "0002_default_categories"),
        ("accounts", "0003_default_roles"),
        ("tickets", "0005_vendor_user_role"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
