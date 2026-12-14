from django.core.management.base import BaseCommand

from apps.operations import services

MARK = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL", "info": "INFO"}


class Command(BaseCommand):
    help = "Print the production configuration checks and the state of the scheduled jobs (same as the System status page)."

    def handle(self, *args, **options):
        failed = 0
        for check in services.configuration_checks():
            failed += check.state == "fail"
            self.stdout.write(f"[{MARK[check.state]}] {check.area} - {check.title}: {check.detail}")
        self.stdout.write("")
        for job in services.job_statuses():
            last = job.last_ok.started_at.strftime("%Y-%m-%d %H:%M") if job.last_ok else "never"
            self.stdout.write(f"[{job.state.upper():5}] {job.name} ({job.schedule}) - last success: {last}")
        if failed:
            self.stdout.write(self.style.WARNING(f"{failed} check(s) need attention before production use."))
