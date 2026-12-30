"""Users, roles and departments in the Django admin site.

Superusers have Django's full forms. For everybody else the admin site follows the same delegation limits as the
application's own pages (audit SEC-008 and SEC-012, Dec 2026): only manage people and roles within your own
permissions, only hand out what you hold yourself, never superuser or staff status. Before, a staff user who may edit
users could tick "superuser" on his own account here.
"""
from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied

from apps.audit_logs.admin_mixins import AuditedAdminMixin, AuditedUserAdminMixin

from . import services
from .models import Department, User

EMPLOYEE_FIELDS = ("employee_id", "designation", "phone", "department", "vendor")
SUPERUSER_ONLY_FIELDS = {"is_superuser", "is_staff", "user_permissions"}


def _without(fieldsets, hidden):
    """The fieldsets without the hidden fields (fields that are not shown are also ignored when sent)."""
    result = []
    for name, options in fieldsets:
        fields = tuple(f for f in options["fields"] if f not in hidden)
        if fields:
            result.append((name, {**options, "fields": fields}))
    return result


@admin.register(User)
class ProjectUserAdmin(AuditedUserAdminMixin, UserAdmin):
    fieldsets = UserAdmin.fieldsets + (("Employee information", {"fields": EMPLOYEE_FIELDS}),)
    add_fieldsets = UserAdmin.add_fieldsets + (("Employee information", {"fields": EMPLOYEE_FIELDS}),)
    list_display = ("username", "email", "first_name", "last_name", "department", "is_active")
    list_filter = UserAdmin.list_filter + ("department",)
    search_fields = UserAdmin.search_fields + ("employee_id",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs if request.user.is_superuser else qs.filter(is_superuser=False)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if request.user.is_superuser:
            return fieldsets
        hidden = set(SUPERUSER_ONLY_FIELDS)
        if not request.user.has_perm("accounts.assign_user_roles"):
            hidden.add("groups")
        return _without(fieldsets, hidden)

    def formfield_for_manytomany(self, db_field, request=None, **kwargs):
        if db_field.name == "groups" and not request.user.is_superuser:
            kwargs["queryset"] = services.assignable_roles(request.user)
        return super().formfield_for_manytomany(db_field, request=request, **kwargs)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and (obj is None or services.can_manage_user(request.user, obj))

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and (obj is None or services.can_manage_user(request.user, obj))

    def user_change_password(self, request, id, form_url=""):
        # needs the same permission as the application's password page
        if not request.user.has_perm("accounts.reset_user_password"):
            raise PermissionDenied
        response = super().user_change_password(request, id, form_url)
        if request.method == "POST" and response.status_code == 302 and str(request.user.pk) != unquote(id):
            User.objects.filter(pk=unquote(id)).update(must_change_password=True)  # audit SEC-015
        return response

    def save_model(self, request, obj, form, change):
        if not change:
            obj.must_change_password = True  # audit SEC-015, like the application's own form
        super().save_model(request, obj, form, change)


@admin.register(Department)
class DepartmentAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "code", "parent", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "code")


admin.site.unregister(Group)


@admin.register(Group)
class AuditedGroupAdmin(AuditedAdminMixin, GroupAdmin):
    """Role (Group) editing is audited, including permission changes."""

    def _may_manage(self, request, role):
        """Like the role pages: default roles are part of the application, others only within the actor's permissions."""
        if request.user.is_superuser or role is None:
            return True
        return services.is_custom_role(role) and services.assignable_roles(request.user).filter(pk=role.pk).exists()

    def formfield_for_manytomany(self, db_field, request=None, **kwargs):
        field = super().formfield_for_manytomany(db_field, request=request, **kwargs)
        if db_field.name == "permissions" and not request.user.is_superuser:
            held = request.user.get_all_permissions()
            own = [p.pk for p in Permission.objects.select_related("content_type")
                   if f"{p.content_type.app_label}.{p.codename}" in held]
            field.queryset = field.queryset.filter(pk__in=own)
        return field

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and self._may_manage(request, obj)

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and self._may_manage(request, obj)
