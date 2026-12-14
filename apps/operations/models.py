"""Operations (Phase 10): a record of every run of a scheduled job (SLA check, email retry, backup...)."""
from django.db import models

from apps.common.models import TimeStampedModel


class JobRun(TimeStampedModel):
    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        OK = "ok", "Succeeded"
        FAILED = "failed", "Failed"

    class Source(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled / command line"
        MANUAL = "manual", "Started from the web page"

    name = models.CharField(max_length=60)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.RUNNING)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.SCHEDULED)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    message = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["-started_at", "-id"]
        indexes = [models.Index(fields=["name", "-started_at"], name="jobrun_name_started_idx")]
        permissions = [("view_systemstatus", "Can view system status (configuration checks, scheduled jobs, backups)")]

    def __str__(self):
        return f"{self.name} {self.started_at:%Y-%m-%d %H:%M} {self.status}"

    @property
    def duration_seconds(self):
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()
