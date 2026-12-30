from datetime import timedelta
from importlib import import_module

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.notifications.models import Notification
from apps.operations.services import record_job


class Command(BaseCommand):
    help = ("Delete READ notifications older than N days (unread ones are always kept) and expired sign-in sessions "
            "(Django's clearsessions).")

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=90)

    def handle(self, *args, **options):
        if options["days"] < 1:
            self.stderr.write("--days must be at least 1")
            return
        cutoff = timezone.now() - timedelta(days=options["days"])
        with record_job("purge_notifications") as run:
            deleted, _ = Notification.objects.filter(is_read=True, created_at__lt=cutoff).delete()
            sessions = clear_expired_sessions()
            run.message = f"{deleted} deleted" + (f", {sessions} expired sessions removed" if sessions else "")
        self.stdout.write(f"Deleted {deleted} read notification(s) older than {options['days']} days.")
        if sessions:
            self.stdout.write(f"Removed {sessions} expired sign-in session(s).")


def clear_expired_sessions():
    """Remove expired sessions like `manage.py clearsessions`; returns how many (database sessions) or 0.

    Sessions are stored in the database and nothing else removes expired ones, so the table grew with every sign-in
    (audit DB-005, Dec 2026). Runs with the daily clean-up."""
    engine = import_module(settings.SESSION_ENGINE)
    count = 0
    if settings.SESSION_ENGINE == "django.contrib.sessions.backends.db":
        from django.contrib.sessions.models import Session
        count = Session.objects.filter(expire_date__lt=timezone.now()).count()
    try:
        engine.SessionStore.clear_expired()
    except NotImplementedError:  # e.g. cookie sessions: nothing stored on the server
        return 0
    return count
