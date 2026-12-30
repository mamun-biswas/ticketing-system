from django.conf import settings
from django.contrib import admin
from django.db import transaction
from django.urls import include, path

if settings.ADMIN_SUPERUSER_ONLY:  # Phase 10: optionally keep the admin site to superusers only
    admin.site.has_permission = lambda request: request.user.is_active and request.user.is_superuser


@transaction.non_atomic_requests
def admin_sign_in(request):
    """The admin site's own sign-in page without a request transaction, like the application's (audit DB-009)."""
    return admin.site.login(request)


urlpatterns = [
    path(f"{settings.ADMIN_URL}login/", admin_sign_in),  # before the admin site; "admin:login" is the same address
    path(settings.ADMIN_URL, admin.site.urls),
    path("accounts/", include("apps.accounts.urls")),
    path("kb/", include("apps.knowledge_base.urls")),
    path("reports/", include("apps.reports.urls")),
    path("incidents/", include("apps.incidents.urls")),
    path("sla/", include("apps.sla.urls")),
    path("notifications/", include("apps.notifications.urls")),
    path("tickets/", include("apps.tickets.urls")),
    path("vendors/", include("apps.vendors.urls")),
    path("audit/", include("apps.audit_logs.urls")),
    path("system/", include("apps.operations.urls")),
    path("", include("apps.dashboard.urls")),
]
