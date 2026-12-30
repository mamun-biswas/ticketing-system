from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import models


class ImmutableRecordError(Exception):
    """Raised when code tries to modify or delete an append-only audit record."""


class AppendOnlyQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ImmutableRecordError("Audit records cannot be updated.")

    def delete(self):
        raise ImmutableRecordError("Audit records cannot be deleted.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ImmutableRecordError("Audit records cannot be updated.")


class AppendOnlyModel(models.Model):
    """Base for records that may only be inserted (no updated_at by design)."""

    objects = AppendOnlyQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableRecordError("Audit records cannot be modified.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRecordError("Audit records cannot be deleted.")


class AuditAction(models.TextChoices):
    CREATE = "create", "Created"
    UPDATE = "update", "Updated"
    DELETE = "delete", "Deleted"
    ACTIVATE = "activate", "Activated"
    DEACTIVATE = "deactivate", "Deactivated"
    PASSWORD_RESET = "password_reset", "Password reset"
    PASSWORD_CHANGE = "password_change", "Password changed"
    ROLE_CHANGE = "role_change", "Roles changed"
    PERMISSION_CHANGE = "permission_change", "Permissions changed"
    DOWNLOAD = "download", "Downloaded"
    ASSIGN = "assign", "Assigned"
    STATUS_CHANGE = "status_change", "Status changed"
    REOPEN = "reopen", "Reopened"
    COMMENT = "comment", "Commented"
    SLA_EVENT = "sla_event", "SLA event"
    EXPORT = "export", "Exported"
    APPROVE = "approve", "Approved"
    REJECT = "reject", "Rejected"
    OTHER = "other", "Other"


class AuditSource(models.TextChoices):
    WEB = "web", "Application"
    ADMIN = "admin", "Admin site"
    SYSTEM = "system", "System"


class AuditLog(AppendOnlyModel):
    """Who did what to which record, when and from where. Insert-only."""

    # no separate index: audit_actor_idx (actor, created_at) serves every lookup by actor (audit DB-003, Dec 2026)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, db_index=False,
                              on_delete=models.SET_NULL, related_name="+")
    actor_username = models.CharField(max_length=150, blank=True)  # snapshot survives user deletion
    action = models.CharField(max_length=30, choices=AuditAction.choices)
    source = models.CharField(max_length=10, choices=AuditSource.choices, default=AuditSource.WEB)
    # Keep its own index (audit DB-006, measured): almost every entry is about a ticket, and filtering by type through
    # `audit_target_idx` (content_type, object_id) reads rows out of date order - 1.7 s instead of 0.16 s at 1M rows.
    content_type = models.ForeignKey(ContentType, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="audit_entries")
    object_id = models.CharField(max_length=64, blank=True)
    object_repr = models.CharField(max_length=255, blank=True)
    changes = models.JSONField(default=dict, blank=True)  # {"field": [old, new]}
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        default_permissions = ("view",)
        indexes = [
            models.Index(fields=["content_type", "object_id"], name="audit_target_idx"),
            models.Index(fields=["created_at"], name="audit_created_idx"),
            models.Index(fields=["actor", "created_at"], name="audit_actor_idx"),
            models.Index(fields=["action"], name="audit_action_idx"),
        ]

    def __str__(self):
        return f"{self.actor_username or 'system'} {self.action} {self.object_repr}".strip()


class LoginEvent(models.TextChoices):
    LOGIN = "login", "Signed in"
    LOGOUT = "logout", "Signed out"
    FAILED = "login_failed", "Failed sign-in"
    BLOCKED = "login_blocked", "Sign-in blocked"  # too many failed attempts (Phase 10)


class LoginHistory(AppendOnlyModel):
    """Sign-in / sign-out / failed sign-in events. Passwords are never stored."""

    # no separate index: `loginhist_user_idx` (user, created_at) serves it (audit DB-006)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                             on_delete=models.SET_NULL, related_name="+", db_index=False)
    username_attempted = models.CharField(max_length=150, blank=True)
    event = models.CharField(max_length=20, choices=LoginEvent.choices)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name_plural = "login history"
        default_permissions = ("view",)
        indexes = [
            models.Index(fields=["created_at"], name="loginhist_created_idx"),
            models.Index(fields=["user", "created_at"], name="loginhist_user_idx"),
            models.Index(fields=["event"], name="loginhist_event_idx"),
        ]

    def __str__(self):
        return f"{self.username_attempted} {self.event}"
