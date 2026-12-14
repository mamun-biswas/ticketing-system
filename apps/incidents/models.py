from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.audit_logs.models import AppendOnlyModel
from apps.common.models import TimeStampedModel
from apps.tickets.models import Ticket


class IncidentCounter(models.Model):
    """One row per year, used to build incident numbers (same approach as tickets)."""

    year = models.PositiveIntegerField(unique=True)
    last_number = models.PositiveIntegerField(default=0)


class Incident(TimeStampedModel):
    """A service disruption or major problem, tracked from declaration to documented resolution."""

    class Severity(models.TextChoices):
        SEV1 = "sev1", "SEV1 - Critical"
        SEV2 = "sev2", "SEV2 - High"
        SEV3 = "sev3", "SEV3 - Medium"
        SEV4 = "sev4", "SEV4 - Low"

    class Status(models.TextChoices):
        NEW = "new", "New"
        INVESTIGATING = "investigating", "Investigating"
        IDENTIFIED = "identified", "Cause identified"
        MONITORING = "monitoring", "Monitoring"
        RESOLVED = "resolved", "Resolved"
        CLOSED = "closed", "Closed"

    number = models.CharField(max_length=20, unique=True, editable=False)
    title = models.CharField(max_length=200)
    description = models.TextField()
    affected_service = models.CharField(max_length=150, blank=True, help_text="System or service that is affected.")
    impact = models.TextField(blank=True, help_text="Who or what is affected and how badly.")
    severity = models.CharField(max_length=4, choices=Severity.choices, default=Severity.SEV3)
    status = models.CharField(max_length=14, choices=Status.choices, default=Status.NEW)
    reported_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="owned_incidents")
    vendor = models.ForeignKey("vendors.Vendor", null=True, blank=True, on_delete=models.SET_NULL, related_name="incidents")
    started_at = models.DateTimeField(default=timezone.now, help_text="When the problem began (not when it was reported).")
    resolved_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    resolution_notes = models.TextField(blank=True)
    root_cause = models.TextField(blank=True)
    preventive_actions = models.TextField(blank=True)
    tickets = models.ManyToManyField(Ticket, through="IncidentTicket", related_name="incidents")

    class Meta:
        ordering = ["-created_at", "-id"]
        permissions = [
            ("assign_incident", "Can assign incident owners and vendors"),
            ("resolve_incident", "Can resolve incidents and write the resolution documentation"),
            ("close_incident", "Can close incidents"),
            ("reopen_incident", "Can reopen incidents"),
            ("link_ticket", "Can link and unlink tickets to incidents"),
        ]
        indexes = [
            models.Index(fields=["status"], name="incident_status_idx"),
            models.Index(fields=["severity", "status"], name="incident_sev_status_idx"),
            models.Index(fields=["owner", "status"], name="incident_owner_status_idx"),
            models.Index(fields=["started_at"], name="incident_started_idx"),
        ]

    def __str__(self):
        return self.number

    @property
    def is_active(self):
        return self.status not in (self.Status.RESOLVED, self.Status.CLOSED)

    @property
    def is_closed(self):
        return self.status == self.Status.CLOSED

    @property
    def duration(self):
        """Time from the start of the problem to resolution (or until now while it is still active)."""
        end = self.resolved_at if self.resolved_at and not self.is_active else timezone.now()
        return max(end - self.started_at, timedelta(0))


class IncidentTicket(models.Model):
    """Link between an incident and a ticket (a ticket may belong to several incidents)."""

    incident = models.ForeignKey(Incident, on_delete=models.PROTECT, related_name="ticket_links")
    ticket = models.ForeignKey(Ticket, on_delete=models.PROTECT, related_name="incident_links")
    linked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [models.UniqueConstraint(fields=["incident", "ticket"], name="uniq_incident_ticket_link")]

    def __str__(self):
        return f"{self.incident.number} <-> {self.ticket.number}"


class IncidentUpdate(AppendOnlyModel):
    """Timeline of an incident: communication updates (kind=comment) and recorded changes (kind=change). Insert-only."""

    class Kind(models.TextChoices):
        COMMENT = "comment", "Update"
        CHANGE = "change", "Change"

    incident = models.ForeignKey(Incident, on_delete=models.PROTECT, related_name="updates")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    author_username = models.CharField(max_length=150, blank=True)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    message = models.TextField(blank=True)
    field = models.CharField(max_length=50, blank=True)
    old_value = models.CharField(max_length=500, blank=True)
    new_value = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        default_permissions = ("view", "add")
        indexes = [models.Index(fields=["incident", "created_at"], name="incupdate_incident_created_idx")]

    def __str__(self):
        return f"{self.incident.number} {self.kind}"
