from django.conf import settings
from django.views.generic import TemplateView

from apps.common.views import PermMixin

from . import services
from .models import JobRun


class SystemStatusView(PermMixin, TemplateView):
    """Read-only overview for administrators: configuration checks, scheduled jobs, backups, recent job runs."""

    permission_required = "operations.view_systemstatus"
    template_name = "operations/status.html"

    def get_context_data(self, **kwargs):
        checks = services.configuration_checks()
        areas = {}
        for check in checks:
            areas.setdefault(check.area, []).append(check)
        counts = {state: sum(c.state == state for c in checks) for state in ("fail", "warn", "ok", "info")}
        return super().get_context_data(
            areas=areas, counts=counts, jobs=services.job_statuses(),
            backups=services.list_backups()[:10], backup_dir=settings.BACKUP_DIR,
            runs=JobRun.objects.all()[:25], **kwargs)
