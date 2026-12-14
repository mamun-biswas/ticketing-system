from django.apps import AppConfig


class SlaConfig(AppConfig):
    name = "apps.sla"
    verbose_name = "SLA"

    def ready(self):
        from . import receivers  # noqa: F401  (connects ticket signal receivers)
