"""Built-in job runner: runs the scheduled jobs on time without Windows Task Scheduler.

`run.bat` and `run_production.bat` start it in a separate, minimised window. It checks every 30 seconds which jobs
are due - from the last recorded run of each job (`JobRun`), so it never doubles up with Task Scheduler or a second
runner: a job that ran recently, from anywhere, is skipped. A failing job is recorded as failed and the runner keeps
going. Stop it with Ctrl+C or by closing its window.
"""
import logging
import time
from datetime import timedelta

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection
from django.utils import timezone

from apps.operations.models import JobRun

logger = logging.getLogger(__name__)

# job name -> (command arguments, interval). Intervals match scripts\register_tasks.bat.
SCHEDULE = {
    "check_sla": ((), timedelta(minutes=5)),
    "send_pending_notifications": ((), timedelta(minutes=10)),
    "purge_notifications": ((), timedelta(days=1)),
    "backup": ((), timedelta(days=1)),
}
POLL_SECONDS = 30


def due_jobs(names, now=None):
    """Jobs whose last scheduled run (any status) started at least one interval ago, or never ran."""
    now = now or timezone.now()
    due = []
    for name in names:
        last = (JobRun.objects.filter(name=name, source=JobRun.Source.SCHEDULED)
                .order_by("-started_at").values_list("started_at", flat=True).first())
        # a little slack so a job started a few seconds late is not skipped for a whole interval
        if last is None or now - last >= SCHEDULE[name][1] - timedelta(seconds=POLL_SECONDS):
            due.append(name)
    return due


class Command(BaseCommand):
    help = "Run the scheduled jobs (SLA check, emails, clean-up, optional daily backup) in a loop."

    def add_arguments(self, parser):
        parser.add_argument("--backup", action="store_true", help="Also make the daily backup.")
        parser.add_argument("--once", action="store_true", help="Run the jobs that are due once, then stop.")

    def handle(self, *args, **options):
        names = [n for n in SCHEDULE if n != "backup" or options["backup"]]
        if not options["once"]:
            self.stdout.write(f"Job runner started ({', '.join(names)}). Keep this window open; Ctrl+C stops it.")
        try:
            while True:
                if not connection.in_atomic_block:  # a long-running loop must drop stale connections, but never
                    close_old_connections()         # the one of a surrounding transaction (e.g. a test case)
                for name in due_jobs(names):
                    self.run_one(name)
                if options["once"]:
                    return
                time.sleep(POLL_SECONDS)
        except KeyboardInterrupt:
            self.stdout.write("Job runner stopped.")

    def run_one(self, name):
        try:
            call_command(name, *SCHEDULE[name][0], stdout=_Quiet(), stderr=_Quiet())
            self.stdout.write(f"{timezone.localtime():%H:%M} {name}: ok")
        except Exception as exc:  # recorded as a failed JobRun by the command itself; keep the runner alive
            logger.exception("Scheduled job %s failed", name)
            self.stdout.write(f"{timezone.localtime():%H:%M} {name}: FAILED - {exc}")


class _Quiet:
    def write(self, *_):
        pass

    def flush(self):
        pass
