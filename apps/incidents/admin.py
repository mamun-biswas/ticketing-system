from django.contrib import admin

from .models import Incident, IncidentTicket, IncidentUpdate


class ViewOnlyAdmin(admin.ModelAdmin):
    """Incidents change only through the application (numbering, workflow, timeline, audit)."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Incident)
class IncidentAdmin(ViewOnlyAdmin):
    list_display = ("number", "title", "severity", "status", "owner", "vendor", "started_at")
    list_filter = ("severity", "status")
    search_fields = ("number", "title", "affected_service")


@admin.register(IncidentUpdate)
class IncidentUpdateAdmin(ViewOnlyAdmin):
    list_display = ("incident", "kind", "field", "author_username", "created_at")


@admin.register(IncidentTicket)
class IncidentTicketAdmin(ViewOnlyAdmin):
    list_display = ("incident", "ticket", "linked_by", "created_at")
