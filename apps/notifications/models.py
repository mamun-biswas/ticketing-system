from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import models

from apps.common.models import TimeStampedModel


class EventType(models.TextChoices):
    TICKET_CREATED = "ticket_created", "New ticket"
    TICKET_ASSIGNED = "ticket_assigned", "Ticket assigned"
    TICKET_UNASSIGNED = "ticket_unassigned", "Ticket unassigned"
    TICKET_STATUS = "ticket_status", "Status changed"
    TICKET_REOPENED = "ticket_reopened", "Ticket reopened"
    TICKET_COMMENT = "ticket_comment", "New comment"
    TICKET_APPROVAL = "ticket_approval", "Ticket awaiting approval"
    TICKET_APPROVED = "ticket_approved", "Ticket approved"
    TICKET_REJECTED = "ticket_rejected", "Ticket not approved"
    SLA_WARNING = "sla_warning", "SLA at risk"
    SLA_BREACH = "sla_breach", "SLA breached"
    INCIDENT_DECLARED = "incident_declared", "New incident"
    INCIDENT_ASSIGNED = "incident_assigned", "Incident assigned"
    INCIDENT_STATUS = "incident_status", "Incident status changed"
    INCIDENT_UPDATE = "incident_update", "Incident update"
    KB_REVIEW = "kb_review", "Article awaiting review"
    KB_PUBLISHED = "kb_published", "Article published"
    KB_RETURNED = "kb_returned", "Article sent back"
    OTHER = "other", "Other"


class EmailStatus(models.TextChoices):
    SKIPPED = "skipped", "Not emailed"      # user has no address or switched this kind of email off
    PENDING = "pending", "Waiting to be sent"
    SENT = "sent", "Sent"
    FAILED = "failed", "Failed"
    SENDING = "sending", "Being sent"  # claimed by one sender, so no other sender sends it too (audit ARCH-005)


class Notification(TimeStampedModel):
    """In-app notification for one user; optionally also emailed (see email_status)."""

    # no separate index: `notif_recipient_read_idx` (recipient, is_read, created_at) serves it (audit DB-006)
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications",
                                  db_index=False)
    event_type = models.CharField(max_length=20, choices=EventType.choices, default=EventType.OTHER)
    title = models.CharField(max_length=200)
    message = models.CharField(max_length=500, blank=True)
    link = models.CharField(max_length=255, blank=True)  # relative URL inside this application
    content_type = models.ForeignKey(ContentType, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    object_id = models.CharField(max_length=64, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    email_status = models.CharField(max_length=10, choices=EmailStatus.choices, default=EmailStatus.SKIPPED)
    email_sent_at = models.DateTimeField(null=True, blank=True)
    email_attempts = models.PositiveSmallIntegerField(default=0)
    email_error = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["recipient", "is_read", "created_at"], name="notif_recipient_read_idx"),
            models.Index(fields=["email_status"], name="notif_email_status_idx"),
        ]

    def __str__(self):
        return f"{self.recipient_id}: {self.title}"


class NotificationPreference(TimeStampedModel):
    """Per-user email choices. In-app notifications are always on. No row means every option is on."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notification_preference")
    email_enabled = models.BooleanField("Send me email notifications", default=True)
    email_assigned = models.BooleanField("When a ticket is assigned to me or my vendor, or I am unassigned", default=True)
    email_status = models.BooleanField("When the status of my tickets changes (including reopened)", default=True)
    email_comments = models.BooleanField("When someone comments on my tickets", default=True)
    email_new_tickets = models.BooleanField("When a new ticket needs assignment (ticket managers)", default=True)
    email_sla = models.BooleanField("When an SLA is at risk or breached on tickets I handle or manage", default=True)
    email_incidents = models.BooleanField("About incidents: declared, assigned to me, status changes and updates", default=True)
    email_knowledge = models.BooleanField("About knowledge articles: review requests, publication, articles sent back", default=True)

    def __str__(self):
        return f"Notification settings of {self.user.get_username()}"
