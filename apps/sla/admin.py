from django.contrib import admin

from apps.audit_logs.admin_mixins import AuditedAdminMixin

from .models import EscalationEvent, EscalationRule, SLACalendar, SLAHoliday, SLAPolicy, TicketSLA, TicketSLAPause


@admin.register(SLACalendar)
class SLACalendarAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "working_days", "start_time", "end_time", "is_active")


@admin.register(SLAHoliday)
class SLAHolidayAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "date", "calendar")
    list_filter = ("calendar",)


@admin.register(SLAPolicy)
class SLAPolicyAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "priority", "response_minutes", "resolution_minutes", "calendar", "is_active")
    list_filter = ("is_active", "priority")


@admin.register(EscalationRule)
class EscalationRuleAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("policy", "metric", "level", "at_percent", "is_active")
    list_filter = ("metric", "is_active")


class ViewOnlyAdmin(admin.ModelAdmin):
    """Ticket clocks are maintained by the application only."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TicketSLA)
class TicketSLAAdmin(ViewOnlyAdmin):
    list_display = ("ticket", "policy", "start_at", "response_due_at", "resolution_due_at", "response_breached", "resolution_breached")
    list_filter = ("response_breached", "resolution_breached")


@admin.register(TicketSLAPause)
class TicketSLAPauseAdmin(ViewOnlyAdmin):
    list_display = ("sla", "reason", "started_at", "ended_at")


@admin.register(EscalationEvent)
class EscalationEventAdmin(ViewOnlyAdmin):
    list_display = ("sla", "rule", "fired_at", "percent_used", "notified")
