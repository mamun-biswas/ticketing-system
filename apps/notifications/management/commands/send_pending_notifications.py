from django.core.management.base import BaseCommand

from apps.operations.services import record_job

from apps.notifications import services


class Command(BaseCommand):
    help = "Send notification emails that are still pending or failed (run it from Task Scheduler/cron if you use a real mail server)."

    def add_arguments(self, parser):
        parser.add_argument("--max-attempts", type=int, default=None, help="Give up after this many attempts (default: setting).")

    def handle(self, *args, **options):
        with record_job("send_pending_notifications") as run:
            total, sent = services.send_pending(options["max_attempts"])
            run.message = f"{total} tried, {sent} sent"
        self.stdout.write(f"{total} email(s) tried, {sent} sent, {total - sent} failed.")
