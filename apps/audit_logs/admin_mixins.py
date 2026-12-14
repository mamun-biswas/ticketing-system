"""Mixin that audits changes made through the Django admin site (users, roles, departments...)."""
from django.contrib.admin.utils import unquote

from .models import AuditAction, AuditSource
from .services import form_changes, log_action, log_changes


class AuditedAdminMixin:
    audit_exclude_fields = ("last_login",)

    def save_model(self, request, obj, form, change):
        changes = form_changes(form, creating=not change, exclude=self.audit_exclude_fields)
        super().save_model(request, obj, form, change)
        if not change or changes:
            log_changes(actor=request.user, obj=obj, changes=changes, request=request,
                        creating=not change, source=AuditSource.ADMIN)

    def delete_model(self, request, obj):
        log_action(actor=request.user, action=AuditAction.DELETE, obj=obj, request=request,
                   source=AuditSource.ADMIN)
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        for obj in queryset:
            log_action(actor=request.user, action=AuditAction.DELETE, obj=obj, request=request,
                       source=AuditSource.ADMIN)
        super().delete_queryset(request, queryset)


class AuditedUserAdminMixin(AuditedAdminMixin):
    """Adds password-change auditing to the admin's user page."""

    def user_change_password(self, request, id, form_url=""):
        response = super().user_change_password(request, id, form_url)
        if request.method == "POST" and response.status_code == 302:
            user = self.get_object(request, unquote(id))
            if user is not None:
                log_action(actor=request.user, action=AuditAction.PASSWORD_RESET, obj=user,
                           request=request, source=AuditSource.ADMIN)
        return response
