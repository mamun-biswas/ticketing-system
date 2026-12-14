from django.contrib import admin

from apps.audit_logs.admin_mixins import AuditedAdminMixin

from .models import KBArticle, KBArticleRevision, KBAttachment, KBCategory, KBTicketLink, KBVote


@admin.register(KBCategory)
class KBCategoryAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "parent", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name",)


class ViewOnlyAdmin(admin.ModelAdmin):
    """Articles change only through the application (workflow, revisions, audit)."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(KBArticle)
class KBArticleAdmin(ViewOnlyAdmin):
    list_display = ("title", "article_type", "category", "status", "audience", "author", "view_count", "updated_at")
    list_filter = ("status", "article_type", "audience")
    search_fields = ("title", "tags")


@admin.register(KBArticleRevision)
class KBArticleRevisionAdmin(ViewOnlyAdmin):
    list_display = ("article", "version", "edited_by_username", "change_note", "created_at")


@admin.register(KBVote)
class KBVoteAdmin(ViewOnlyAdmin):
    list_display = ("article", "user", "helpful")


@admin.register(KBTicketLink)
class KBTicketLinkAdmin(ViewOnlyAdmin):
    list_display = ("article", "ticket", "linked_by", "created_at")


@admin.register(KBAttachment)
class KBAttachmentAdmin(ViewOnlyAdmin):
    """Metadata only - the files are served by the permission-checked, audited views of the knowledge base."""

    list_display = ("original_name", "article", "size", "uploaded_by", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("original_name",)
    exclude = ("file",)

