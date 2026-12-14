"""Volume tests (technical audit TEST-002, Dec 2026): 3,000 tickets with running SLAs.

They check what makes pages slow as data grows, without timing anything (timings depend on the machine):
the number of queries stays the same, figures are counted without loading full records, and the SLA clock does a
bounded amount of work per SLA however long it has been running. Tagged "volume": `manage.py test --exclude-tag
volume` skips them (about 10 s). Invented data only.
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase, tag
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.dashboard import services as ds
from apps.reports import services as reports
from apps.sla import services as sla
from apps.sla.clock import WorkClock
from apps.sla.models import SLAPolicy, TicketSLA
from apps.tickets.models import Category, Ticket, TicketHistory

User = get_user_model()
PW = "Str0ng-Test-Pass!"
N = 3000


def make_user(username, role):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, first_name=username.title(),
                                    last_name="Example")
    user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


def seed(count, requester, start=0):
    """`count` open tickets with running SLAs that started 1 hour to 400 days ago, and one history row each."""
    cat = Category.objects.get(name="Software issue", parent__isnull=True)
    priorities = list(Ticket.Priority.values)
    tickets = Ticket.objects.bulk_create(
        Ticket(number=f"VOL-{start + i:06d}", title=f"Example volume ticket {start + i}", description="Example.",
               category=cat, requester=requester, created_by=requester, priority=priorities[i % 4],
               status=(Ticket.Status.OPEN, Ticket.Status.IN_PROGRESS, Ticket.Status.NEW)[i % 3]) for i in range(count))
    policies = {p.priority: p for p in SLAPolicy.objects.filter(is_active=True)}
    now = timezone.now()
    TicketSLA.objects.bulk_create(
        TicketSLA(ticket=t, policy=policies[t.priority], start_at=now - timedelta(hours=1 + (i * 3217) % (400 * 24)),
                  response_minutes=policies[t.priority].response_minutes,
                  resolution_minutes=policies[t.priority].resolution_minutes,
                  response_due_at=now + timedelta(hours=(i % 50) - 25), resolution_due_at=now + timedelta(hours=(i % 90) - 30),
                  response_breached=(i % 11 == 0))
        for i, t in enumerate(tickets))
    TicketHistory.objects.bulk_create(TicketHistory(ticket=t, actor=requester, field="status", old_value="new",
                                                    new_value=t.status) for t in tickets)


@tag("volume")
class VolumeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("ada", "System Administrator")
        cls.requester = make_user("rafi", "Requester")
        seed(20, cls.requester)

    def page_queries(self, user, url):
        self.client.force_login(user)
        self.client.get(url)  # warm-up (permissions, caches)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(ctx)

    def test_queries_and_work_do_not_grow_with_3000_tickets(self):
        pages = [(self.admin, "/"), (self.admin, reverse("sla:overview")),
                 (self.admin, reverse("reports:detail", args=["periods"])),
                 (self.admin, reverse("reports:detail", args=["sla"])), (self.admin, reverse("tickets:ticket_list")),
                 (self.requester, "/")]
        small = [self.page_queries(user, url) for user, url in pages]
        seed(N, self.requester, start=1000)
        self.assertEqual(TicketSLA.objects.filter(resolution_met_at__isnull=True).count(), N + 20)
        large = [self.page_queries(user, url) for user, url in pages]
        self.assertEqual(large, small, list(zip([u for _, u in pages], small, large)))

    def test_figures_do_not_load_full_records(self):
        seed(N, self.requester, start=1000)
        now = timezone.now()
        self.admin.has_perm("x")  # permissions loaded once
        loaded = []
        original = TicketSLA.from_db.__func__

        def counting(cls, *args, **kwargs):
            loaded.append(cls.__name__)
            return original(cls, *args, **kwargs)
        with mock.patch.object(TicketSLA, "from_db", classmethod(counting)), \
                mock.patch.object(Ticket, "from_db", classmethod(counting)):
            sla.compliance(self.admin, 30, now)
            counts = sla.quick_state_counts(sla.active_slas(self.admin).filter(ticket__status__in=ds.UNRESOLVED), now)
            reports.period_report(self.admin, reports.ReportFilters(mode="yearly"))
            ds.recent_activity(self.admin, Ticket.objects.all())
        self.assertEqual(sum(counts.values()), N + 20)
        self.assertLessEqual(len(loaded), ds.RECENT_LIMIT)  # only the tickets of the recent-activity rows

    def test_overview_clock_work_is_bounded_per_sla(self):
        seed(N, self.requester, start=1000)
        with mock.patch.object(WorkClock, "_window", autospec=True, side_effect=WorkClock._window) as window:
            data = sla.overview(self.admin, now=timezone.now())
        self.assertEqual(data["total"], N + 20)
        # each SLA: at most 2 partial days per seconds_between (x2 metrics) + due-date search; was one per day (up to 400)
        self.assertLess(window.call_count, 40 * (N + 20))
