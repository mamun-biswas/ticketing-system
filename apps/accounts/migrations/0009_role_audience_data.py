"""Every existing role gets a RoleProfile (Dec 2026): "Vendor User" is for vendor users, every other role (default and
custom) for internal organisation users. Until now vendor users could only hold "Vendor User", so no existing
assignment becomes invalid. No permissions change. Reversible (the profiles are removed).
"""
from django.db import migrations

VENDOR_ROLES = ("Vendor User",)


def create_profiles(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    RoleProfile = apps.get_model("accounts", "RoleProfile")
    for group in Group.objects.all():
        RoleProfile.objects.get_or_create(
            role=group, defaults={"audience": "vendor" if group.name in VENDOR_ROLES else "internal"})


def remove_profiles(apps, schema_editor):
    apps.get_model("accounts", "RoleProfile").objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [("accounts", "0008_role_audience"), ("tickets", "0005_vendor_user_role")]  # creates "Vendor User"
    operations = [migrations.RunPython(create_profiles, remove_profiles)]
