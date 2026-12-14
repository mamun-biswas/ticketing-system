from django.contrib import admin
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import Group

from apps.audit_logs.admin_mixins import AuditedAdminMixin, AuditedUserAdminMixin

from .models import Department, User

EMPLOYEE_FIELDS = ("employee_id", "designation", "phone", "department", "vendor")


@admin.register(User)
class ProjectUserAdmin(AuditedUserAdminMixin, UserAdmin):
    fieldsets = UserAdmin.fieldsets + (("Employee information", {"fields": EMPLOYEE_FIELDS}),)
    add_fieldsets = UserAdmin.add_fieldsets + (("Employee information", {"fields": EMPLOYEE_FIELDS}),)
    list_display = ("username", "email", "first_name", "last_name", "department", "is_active")
    list_filter = UserAdmin.list_filter + ("department",)
    search_fields = UserAdmin.search_fields + ("employee_id",)


@admin.register(Department)
class DepartmentAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "code", "parent", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "code")


admin.site.unregister(Group)


@admin.register(Group)
class AuditedGroupAdmin(AuditedAdminMixin, GroupAdmin):
    """Role (Group) editing is audited, including permission changes."""
