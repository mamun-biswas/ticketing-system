from django.contrib import admin

from apps.audit_logs.admin_mixins import AuditedAdminMixin

from .models import Category, Ticket, TicketAttachment, TicketComment, TicketHistory


@admin.register(Category)
class CategoryAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "parent", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name",)


class ViewOnlyAdmin(admin.ModelAdmin):
    """Tickets and their records change only through the application (numbering, history, audit, validation)."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Ticket)
class TicketAdmin(ViewOnlyAdmin):
    list_display = ("number", "title", "status", "priority", "requester", "assignee", "vendor", "created_at")
    list_filter = ("status", "priority")
    search_fields = ("number", "title", "requester__username")


@admin.register(TicketComment)
class TicketCommentAdmin(ViewOnlyAdmin):
    list_display = ("ticket", "author", "is_internal", "created_at")


@admin.register(TicketAttachment)
class TicketAttachmentAdmin(ViewOnlyAdmin):
    list_display = ("ticket", "original_name", "size", "uploaded_by", "created_at")


@admin.register(TicketHistory)
class TicketHistoryAdmin(ViewOnlyAdmin):
    list_display = ("ticket", "field", "old_value", "new_value", "actor_username", "created_at")
