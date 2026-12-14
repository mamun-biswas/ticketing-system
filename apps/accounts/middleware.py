"""Idle session timeout (Phase 10): sign out after SESSION_IDLE_TIMEOUT_MINUTES without a request (0 = off)."""
import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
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
                    return redirect(f"{login_url}?next={request.get_full_path()}")
                return redirect(login_url)
            request.session[SESSION_KEY] = now
        return self.get_response(request)
