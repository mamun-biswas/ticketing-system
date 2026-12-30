import uuid
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Case, Q, Value, When
from django.db.models.functions import Lower

from apps.audit_logs.models import AppendOnlyModel
from apps.common.models import TimeStampedModel


class Category(TimeStampedModel):
    """Two-level ticket category: top-level category and (optional) subcategories."""

    name = models.CharField(max_length=100)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="children")
    is_active = models.BooleanField(default=True)
    # Departments whose ticket assigners receive the "New ticket" notification for this category. Notification
    # recipients ONLY: never assignment, routing, visibility, permissions, SLA or workflow
    # (docs/NEW_TICKET_NOTIFICATION_RECIPIENTS.md, Dec 2026). No column on this table: rows in CategoryHandlingDepartment.
    handling_departments = models.ManyToManyField("accounts.Department", through="CategoryHandlingDepartment",
                                                  blank=True, related_name="handled_categories")

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "categories"
        constraints = [
            models.UniqueConstraint(Lower("name"), condition=Q(parent__isnull=True), name="uniq_category_name_top_ci",
                                    violation_error_message="A category with this name already exists."),
            models.UniqueConstraint(Lower("name"), "parent", condition=Q(parent__isnull=False),
                                    name="uniq_category_name_per_parent_ci",
                                    violation_error_message="This category already has a subcategory with this name."),
        ]

    def __str__(self):
        return f"{self.parent.name} › {self.name}" if self.parent_id else self.name

    def clean(self):
        super().clean()
        if self.parent_id:
            if self.pk and self.parent_id == self.pk:
                raise ValidationError({"parent": "A category cannot be its own parent."})
            if self.parent.parent_id:
                raise ValidationError({"parent": "Only two levels are supported: choose a top-level category as parent."})
            if self.pk and self.children.exists():
                raise ValidationError({"parent": "This category has subcategories, so it cannot become a subcategory."})


class CategoryHandlingDepartment(models.Model):
    """One department that handles tickets of a category - used only to choose who receives "New ticket".

    A sub-department is included only when it has its own row (no automatic hierarchy). A department in use cannot
    be deleted (PROTECT); the application only deactivates departments, and inactive ones are ignored."""

    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name="handling_links")
    department = models.ForeignKey("accounts.Department", on_delete=models.PROTECT, related_name="handled_category_links")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # the unique pair also serves look-ups by category; department has its own foreign-key index
        constraints = [models.UniqueConstraint(fields=["category", "department"], name="uniq_category_handling_department")]

    def __str__(self):
        return f"{self.category} → {self.department}"


class TicketCounter(models.Model):
    """One row per year; used to build gap-free ticket numbers (portable, no DB sequences)."""

    year = models.PositiveIntegerField(unique=True)
    last_number = models.PositiveIntegerField(default=0)


class Ticket(TimeStampedModel):
    class Status(models.TextChoices):
        APPROVAL = "approval", "Awaiting approval"   # raised by a vendor user; staff must approve before work starts
        NEW = "new", "New"
        OPEN = "open", "Open"
        IN_PROGRESS = "in_progress", "In progress"
        PENDING = "pending", "Pending"
        RESOLVED = "resolved", "Resolved"
        CLOSED = "closed", "Closed"
        REOPENED = "reopened", "Reopened"
        REJECTED = "rejected", "Rejected"            # vendor-raised ticket not approved (final, read-only)

    class Priority(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"
        CRITICAL = "critical", "Critical"

    number = models.CharField(max_length=20, unique=True, editable=False)
    title = models.CharField(max_length=200)
    description = models.TextField()
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="tickets")
    subcategory = models.ForeignKey(Category, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name="subcategory_tickets")
    priority = models.CharField(max_length=10, choices=Priority.choices, default=Priority.MEDIUM)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.NEW)
    requester = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="requested_tickets")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="assigned_tickets")
    vendor = models.ForeignKey("vendors.Vendor", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="tickets")
    resolution = models.TextField(blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    # Approval of tickets raised by vendor users (requires_approval stays True as a record after the decision).
    requires_approval = models.BooleanField(default=False)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    # Sort key for "priority" (critical first), computed and stored by the database itself - it can never differ from
    # `priority` - and indexed together with created_at, so sorting the ticket list by priority reads the index instead
    # of ranking and sorting every ticket (audit LT-08, Dec 2026: 413 ms at 100,000 tickets).
    priority_rank = models.GeneratedField(
        expression=Case(When(priority="critical", then=Value(0)), When(priority="high", then=Value(1)),
                        When(priority="medium", then=Value(2)), default=Value(3)),
        output_field=models.SmallIntegerField(), db_persist=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        permissions = [
            ("assign_ticket", "Can assign tickets to staff and vendors"),
            ("change_ticket_status", "Can move tickets between working statuses (open, in progress, pending)"),
            ("resolve_ticket", "Can mark tickets as resolved"),
            ("close_ticket", "Can close tickets"),
            ("reopen_ticket", "Can reopen tickets"),
            ("view_all_tickets", "Can view all tickets (not only own/assigned)"),
            ("create_ticket_for_others", "Can create tickets on behalf of other users"),
            ("view_internal_note", "Can view internal notes"),
            ("add_internal_note", "Can add internal notes"),
            ("approve_ticket", "Can approve or reject tickets raised by vendor users"),
        ]
        indexes = [
            models.Index(fields=["status"], name="ticket_status_idx"),
            models.Index(fields=["priority"], name="ticket_priority_idx"),
            models.Index(fields=["assignee", "status"], name="ticket_assignee_status_idx"),
            models.Index(fields=["vendor", "status"], name="ticket_vendor_status_idx"),
            # (no separate requester index: the requester foreign key has its own - audit DB-001, Dec 2026)
            models.Index(fields=["created_at"], name="ticket_created_idx"),
            models.Index(fields=["priority_rank", "-created_at"], name="ticket_priority_rank_idx"),  # LT-08
        ]
        # Only known values, also for data written outside the application (audit DB-002, Dec 2026). A new status or
        # priority needs a migration that replaces these constraints.
        constraints = [
            models.CheckConstraint(condition=Q(status__in=["approval", "new", "open", "in_progress", "pending", "resolved",
                                                           "closed", "reopened", "rejected"]), name="ticket_status_valid"),
            models.CheckConstraint(condition=Q(priority__in=["low", "medium", "high", "critical"]), name="ticket_priority_valid"),
        ]

    def __str__(self):
        return self.number

    def clean(self):
        super().clean()
        if self.subcategory_id and self.subcategory.parent_id != self.category_id:
            raise ValidationError({"subcategory": "The subcategory does not belong to the selected category."})

    @property
    def is_final(self):
        return self.status in (self.Status.RESOLVED, self.Status.CLOSED)

    @property
    def is_closed(self):
        """Read-only: closed (until reopened) or rejected (final)."""
        return self.status in (self.Status.CLOSED, self.Status.REJECTED)

    @property
    def awaiting_approval(self):
        return self.status == self.Status.APPROVAL


class TicketComment(TimeStampedModel):
    """Conversation entry. Internal notes are only visible to staff with `view_internal_note`. Never edited."""

    # no separate index: `comment_ticket_created_idx` (ticket, created_at) serves look-ups by ticket (audit DB-006)
    ticket = models.ForeignKey(Ticket, on_delete=models.PROTECT, related_name="comments", db_index=False)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    body = models.TextField()
    is_internal = models.BooleanField(default=False)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["ticket", "created_at"], name="comment_ticket_created_idx")]

    def __str__(self):
        return f"{self.ticket.number} comment #{self.pk}"


def ticket_attachment_path(instance, filename):
    return f"ticket_attachments/{instance.ticket_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}"


class TicketAttachment(TimeStampedModel):
    ticket = models.ForeignKey(Ticket, on_delete=models.PROTECT, related_name="attachments")
    comment = models.ForeignKey(TicketComment, null=True, blank=True, on_delete=models.PROTECT,
                                related_name="attachments")
    file = models.FileField(upload_to=ticket_attachment_path, max_length=255)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120)
    size = models.PositiveIntegerField()
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.ticket.number}: {self.original_name}"


class TicketHistory(AppendOnlyModel):
    """User-facing timeline of field changes on a ticket (insert-only)."""

    # no separate index: `tickethist_ticket_created_idx` (ticket, created_at) serves look-ups by ticket (audit DB-006)
    ticket = models.ForeignKey(Ticket, on_delete=models.PROTECT, related_name="history", db_index=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+")
    actor_username = models.CharField(max_length=150, blank=True)
    field = models.CharField(max_length=50)
    old_value = models.CharField(max_length=500, blank=True)
    new_value = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name_plural = "ticket history"
        default_permissions = ("view",)
        indexes = [models.Index(fields=["ticket", "created_at"], name="tickethist_ticket_created_idx"),
                   # newest changes first across all tickets (dashboard "Recent activity", audit QUERY-003)
                   models.Index(fields=["created_at", "id"], name="tickethist_created_idx")]

    def __str__(self):
        return f"{self.ticket.number} {self.field}: {self.old_value} -> {self.new_value}"
