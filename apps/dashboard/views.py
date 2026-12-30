import logging
import os

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.http import JsonResponse
from django.shortcuts import render

from apps.reports import services as report_services

from . import services

logger = logging.getLogger(__name__)


@login_required
def home(request):
    context = services.dashboard(request.user)
    context.update(reports=report_services.available_reports(request.user))
    return render(request, "dashboard/home.html", context)


def health(request):
    """Unauthenticated liveness probe. Returns no sensitive information."""
    return JsonResponse({"status": "ok"})


def readiness(request):
    """Unauthenticated readiness probe (Phase 4): 200 when the database answers and the uploads folder is usable,
    otherwise 503 - for a load balancer or monitor to stop sending users to a process that cannot serve them.
    The reason goes to the log only; the response never says what failed."""
    problems = []
    try:
        ContentType.objects.values_list("pk", flat=True).first()
    except Exception as exc:  # any database error means "not ready"
        problems.append(f"database: {exc.__class__.__name__}")
    media = os.fspath(settings.MEDIA_ROOT)
    usable = (os.access(media, os.R_OK | os.W_OK) if os.path.isdir(media)  # created with the first upload
              else not os.path.exists(media) and os.access(os.path.dirname(media), os.W_OK))
    if not usable:
        problems.append("uploads folder not usable")
    if problems:
        logger.warning("Readiness check failed: %s", "; ".join(problems))
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})
