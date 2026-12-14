from django.contrib import admin

from .models import Notification, NotificationPreference


class ViewOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Notification)
class NotificationAdmin(ViewOnlyAdmin):
    list_display = ("created_at", "recipient", "event_type", "title", "is_read", "email_status")
    list_filter = ("event_type", "is_read", "email_status")
    search_fields = ("title", "recipient__username")


@admin.register(NotificationPreference)
class NotificationPreferenceAdmin(ViewOnlyAdmin):
    list_display = ("user", "email_enabled", "email_assigned", "email_status", "email_comments", "email_new_tickets")
