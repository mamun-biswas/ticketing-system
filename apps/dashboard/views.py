from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render

from apps.reports import services as report_services

from . import services


@login_required
def home(request):
    context = services.dashboard(request.user)
    context.update(reports=report_services.available_reports(request.user))
    return render(request, "dashboard/home.html", context)


def health(request):
    """Unauthenticated liveness probe. Returns no sensitive information."""
    return JsonResponse({"status": "ok"})
