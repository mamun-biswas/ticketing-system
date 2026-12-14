from django.contrib import admin

from .models import AuditLog, LoginHistory


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AuditLog)
class AuditLogAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "actor_username", "action", "content_type", "object_repr", "source")
    list_filter = ("action", "source")
    search_fields = ("actor_username", "object_repr")


@admin.register(LoginHistory)
class LoginHistoryAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "username_attempted", "event", "ip_address")
    list_filter = ("event",)
    search_fields = ("username_attempted",)
