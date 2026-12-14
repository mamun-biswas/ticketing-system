from django.apps import AppConfig


class VendorsConfig(AppConfig):
    name = "apps.vendors"
    verbose_name = "Vendors"

    def ready(self):
        from . import signals  # noqa: F401
