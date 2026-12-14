from django.core.management.base import BaseCommand

from apps.operations.services import record_job

from apps.sla import services


class Command(BaseCommand):
    help = ("Evaluate all unresolved ticket SLAs: record breaches and fire escalation notifications. "
            "Schedule it (e.g. every 5 minutes in Windows Task Scheduler) so alerts are sent on time.")

    def handle(self, *args, **options):
        with record_job("check_sla") as run:
            result = services.run_check()
            run.message = "{checked} checked, {new_breaches} new breach(es), {escalations} escalation(s), {errors} error(s)".format(
                **{"checked": 0, "new_breaches": 0, "escalations": 0, "errors": 0, **result})
        self.stdout.write("SLA check: {checked} ticket(s) checked, {new_breaches} new breach(es), "
                          "{escalations} escalation(s) fired, {errors} error(s).".format(**{
                              "checked": 0, "new_breaches": 0, "escalations": 0, "errors": 0, **result}))
