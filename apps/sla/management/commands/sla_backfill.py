from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.sla import services
from apps.tickets.models import Ticket


class Command(BaseCommand):
    help = ("Start SLAs for OPEN tickets that have none (for example tickets created before Phase 6). "
            "The clock starts at the ticket's creation time, so old tickets may be breached immediately; "
            "use --max-age-days to limit this. Run check_sla afterwards to record breaches.")

    def add_arguments(self, parser):
        parser.add_argument("--max-age-days", type=int, default=None, help="Only tickets created in the last N days.")

    def handle(self, *args, **options):
        qs = Ticket.objects.filter(status__in=[s.value for s in Ticket.Status if s.value not in ("resolved", "closed")], sla__isnull=True)
        if options["max_age_days"]:
            qs = qs.filter(created_at__gte=timezone.now() - timedelta(days=options["max_age_days"]))
        started = sum(1 for ticket in qs if services.attach_sla(ticket))
        self.stdout.write(f"Started {started} SLA(s) for open tickets without one.")
