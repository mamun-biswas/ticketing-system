from datetime import time

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower

from apps.common.models import TimeStampedModel
from apps.tickets.models import Ticket

WEEKDAY_CHOICES = [(6, "Sunday"), (0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"), (4, "Friday"), (5, "Saturday")]


class SLACalendar(TimeStampedModel):
    """Working time used to count SLA minutes (e.g. Sunday-Thursday 09:00-17:00). Policies without a calendar run 24x7."""

    name = models.CharField(max_length=100)
    working_days = models.CharField(max_length=20, help_text="Comma separated weekday numbers (Monday=0 ... Sunday=6).")
    start_time = models.TimeField(default=time(9, 0))
    end_time = models.TimeField(default=time(17, 0))
    description = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "business calendar"
        constraints = [models.UniqueConstraint(Lower("name"), name="uniq_sla_calendar_name_ci",
                                               violation_error_message="A calendar with this name already exists.")]

    def __str__(self):
        return self.name

    @property
    def weekdays(self):
        return sorted({int(x) for x in self.working_days.split(",") if x.strip() != ""})

    @property
    def weekday_names(self):
        names = dict(WEEKDAY_CHOICES)
        return [names[d] for d, _ in WEEKDAY_CHOICES if d in self.weekdays]

    def clean(self):
        super().clean()
        if not self.weekdays:
            raise ValidationError({"working_days": "Select at least one working day."})
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            raise ValidationError({"end_time": "Closing time must be after opening time."})


class SLAHoliday(TimeStampedModel):
    """A non-working date for a calendar."""

    calendar = models.ForeignKey(SLACalendar, on_delete=models.CASCADE, related_name="holidays")
    date = models.DateField()
    name = models.CharField(max_length=100)

    class Meta:
        ordering = ["date"]
        constraints = [models.UniqueConstraint(fields=["calendar", "date"], name="uniq_sla_holiday_per_calendar",
                                               violation_error_message="This date is already a holiday in the calendar.")]

    def __str__(self):
        return f"{self.name} ({self.date:%d %b %Y})"


class SLAPolicy(TimeStampedModel):
    """Targets for tickets of one priority. Edits apply to new tickets (and to tickets whose priority changes)."""

    name = models.CharField(max_length=100)
    priority = models.CharField(max_length=10, choices=Ticket.Priority.choices)
    response_minutes = models.PositiveIntegerField(help_text="Time to first response, in working minutes of the calendar.")
    resolution_minutes = models.PositiveIntegerField(help_text="Time to resolution, in working minutes of the calendar.")
    calendar = models.ForeignKey(SLACalendar, null=True, blank=True, on_delete=models.PROTECT, related_name="policies")
    pause_while_pending = models.BooleanField(default=True, help_text="Stop the clock while the ticket is Pending (waiting for someone).")
    description = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "SLA policies"
        permissions = [("run_sla_check", "Can run the SLA check manually")]
        constraints = [
            models.UniqueConstraint(Lower("name"), name="uniq_sla_policy_name_ci",
                                    violation_error_message="A policy with this name already exists."),
            models.UniqueConstraint(fields=["priority"], condition=Q(is_active=True), name="uniq_active_sla_policy_per_priority",
                                    violation_error_message="There is already an active policy for this priority."),
            models.CheckConstraint(condition=Q(response_minutes__gte=1) & Q(resolution_minutes__gte=1), name="sla_minutes_positive"),
            models.CheckConstraint(condition=Q(resolution_minutes__gte=F("response_minutes")), name="sla_resolution_after_response",
                                   violation_error_message="The resolution time cannot be shorter than the response time."),
        ]

    def __str__(self):
        return self.name


class EscalationRule(TimeStampedModel):
    """Who is told when a ticket has used up `at_percent` % of a target (100 = the target is breached)."""

    class Metric(models.TextChoices):
        RESPONSE = "response", "First response"
        RESOLUTION = "resolution", "Resolution"

    policy = models.ForeignKey(SLAPolicy, on_delete=models.CASCADE, related_name="rules")
    metric = models.CharField(max_length=12, choices=Metric.choices)
    level = models.PositiveSmallIntegerField(help_text="Escalation level (1 = first warning).")
    at_percent = models.PositiveSmallIntegerField(help_text="Fire when this % of the target time has been used (100 = breach, 150 = 50% overdue).")
    notify_assignee = models.BooleanField(default=True)
    notify_managers = models.BooleanField("Notify ticket managers", default=False)
    notify_vendor = models.BooleanField("Notify the assigned vendor's users", default=False)
    notify_user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
                                    verbose_name="Also notify this person")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["policy", "metric", "level"]
        constraints = [
            models.UniqueConstraint(fields=["policy", "metric", "level"], name="uniq_rule_level"),
            models.UniqueConstraint(fields=["policy", "metric", "at_percent"], name="uniq_rule_percent"),
            models.CheckConstraint(condition=Q(at_percent__gte=1) & Q(at_percent__lte=1000), name="rule_percent_range",
                                   violation_error_message="Enter a percentage between 1 and 1000."),
            models.CheckConstraint(condition=Q(level__gte=1), name="rule_level_positive",
                                   violation_error_message="The level must be at least 1."),
        ]

    def __str__(self):
        return f"{self.policy.name}: {self.get_metric_display()} level {self.level} at {self.at_percent}%"

    @property
    def has_recipient(self):
        return self.notify_assignee or self.notify_managers or self.notify_vendor or self.notify_user_id is not None


class TicketSLA(TimeStampedModel):
    """The SLA clock of one ticket. Targets are copied from the policy when the SLA starts."""

    ticket = models.OneToOneField(Ticket, on_delete=models.PROTECT, related_name="sla")
    policy = models.ForeignKey(SLAPolicy, on_delete=models.PROTECT, related_name="ticket_slas")
    start_at = models.DateTimeField()
    response_minutes = models.PositiveIntegerField()
    resolution_minutes = models.PositiveIntegerField()
    response_due_at = models.DateTimeField(null=True, blank=True)
    resolution_due_at = models.DateTimeField(null=True, blank=True)  # empty while the clock is paused
    responded_at = models.DateTimeField(null=True, blank=True)
    resolution_met_at = models.DateTimeField(null=True, blank=True)  # set while the ticket is resolved/closed
    response_breached = models.BooleanField(default=False)
    response_breached_at = models.DateTimeField(null=True, blank=True)
    resolution_breached = models.BooleanField(default=False)
    resolution_breached_at = models.DateTimeField(null=True, blank=True)
    is_paused = models.BooleanField(default=False)
    pause_reason = models.CharField(max_length=10, blank=True)

    class Meta:
        verbose_name = "ticket SLA"
        indexes = [
            models.Index(fields=["resolution_met_at"], name="ticketsla_met_idx"),
            models.Index(fields=["response_breached", "resolution_breached"], name="ticketsla_breach_idx"),
        ]

    def __str__(self):
        return f"SLA of {self.ticket.number}"


class TicketSLAPause(models.Model):
    """A period during which a ticket's SLA clock does not run."""

    class Reason(models.TextChoices):
        PENDING = "pending", "Waiting (pending)"
        RESOLVED = "resolved", "Resolved / closed"

    sla = models.ForeignKey(TicketSLA, on_delete=models.CASCADE, related_name="pauses")
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    reason = models.CharField(max_length=10, choices=Reason.choices)

    class Meta:
        ordering = ["started_at", "id"]
        indexes = [models.Index(fields=["sla", "started_at"], name="slapause_sla_started_idx")]

    def __str__(self):
        return f"{self.sla} paused ({self.reason})"


class EscalationEvent(models.Model):
    """Record that an escalation rule fired for a ticket (each rule fires once per ticket)."""

    sla = models.ForeignKey(TicketSLA, on_delete=models.CASCADE, related_name="escalations")
    rule = models.ForeignKey(EscalationRule, on_delete=models.PROTECT, related_name="events")
    fired_at = models.DateTimeField()
    percent_used = models.PositiveIntegerField()
    notified = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["fired_at", "id"]
        constraints = [models.UniqueConstraint(fields=["sla", "rule"], name="uniq_escalation_once")]

    def __str__(self):
        return f"{self.sla}: {self.rule}"
