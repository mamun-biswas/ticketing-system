from django.apps import AppConfig


class AuditLogsConfig(AppConfig):
    name = "apps.audit_logs"
    verbose_name = "Audit Logs"

    def ready(self):
        from . import signals  # noqa: F401  (connects login/logout signal receivers)
