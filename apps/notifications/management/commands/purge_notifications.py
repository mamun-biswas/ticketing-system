from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.notifications.models import Notification
from apps.operations.services import record_job


class Command(BaseCommand):
    help = "Delete READ notifications older than N days (unread ones are always kept)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=90)

    def handle(self, *args, **options):
        if options["days"] < 1:
            self.stderr.write("--days must be at least 1")
            return
        cutoff = timezone.now() - timedelta(days=options["days"])
        with record_job("purge_notifications") as run:
            deleted, _ = Notification.objects.filter(is_read=True, created_at__lt=cutoff).delete()
            run.message = f"{deleted} deleted"
        self.stdout.write(f"Deleted {deleted} read notification(s) older than {options['days']} days.")
