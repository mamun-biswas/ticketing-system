"""Idle session timeout (Phase 10): sign out after SESSION_IDLE_TIMEOUT_MINUTES without a request (0 = off).
Mandatory password change (audit SEC-015, Dec 2026): nothing else is possible until it is done."""
import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import redirect
from django.urls import reverse

SESSION_KEY = "_tv_last_seen"
STARTED_KEY = "_tv_started"


class IdleSessionTimeoutMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        limit = getattr(settings, "SESSION_IDLE_TIMEOUT_MINUTES", 0) * 60
        if limit and request.user.is_authenticated:
            now = int(time.time())
            last = request.session.get(SESSION_KEY)
            started = request.session.setdefault(STARTED_KEY, now)
            # Saving the "last seen" time renews the session's expiry date, so the absolute limit
            # (SESSION_COOKIE_AGE, 8 hours) is enforced here as well.
            if (last is not None and now - last > limit) or now - started > settings.SESSION_COOKIE_AGE:
                logout(request)
                messages.info(request, "You were signed out after a period of inactivity. Please sign in again.")
                login_url = reverse(settings.LOGIN_URL)
                if request.method == "GET" and not request.path.startswith(login_url):
                    # encodes the address: with several filters everything after the first "&" was lost (audit CODE-007)
                    return redirect_to_login(request.get_full_path(), login_url)
                return redirect(login_url)
            request.session[SESSION_KEY] = now
        return self.get_response(request)


class PasswordChangeRequiredMiddleware:
    """People whose password was set by an administrator choose an own one first.

    Checked in `process_view`, which every address passes before its view runs - pages, downloads, saves, JSON answers
    and the Django admin site - so a new page is protected without doing anything for it. A save is not carried out;
    a page that was asked for opens after the change (`next`)."""

    OPEN = {"accounts:password_change", "accounts:logout", "accounts:login", "dashboard:health", "dashboard:readiness"}

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.resolver_match.view_name in self.OPEN or not getattr(request.user, "must_change_password", False):
            return None
        address = reverse("accounts:password_change")
        if request.method == "GET" and request.get_full_path() != "/":
            return redirect_to_login(request.get_full_path(), address)  # only builds "address?next=..."
        return redirect(address)
