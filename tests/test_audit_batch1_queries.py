"""Audit Batch 1 (Dec 2026): SLA compliance and the monthly/yearly report computed without loading whole records
(QUERY-001, QUERY-002), and query-count budgets for the main pages (TEST-001).

The equivalence tests keep a copy of the previous Python implementations and compare their output with the new
database-side versions on a varied data set (every priority, period boundaries, missing dates, breaches, ticket
visibility). Invented data only.
"""
import random
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.db.models import Q
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.reports import services as reports
from apps.reports.services import ReportFilters
from apps.sla import services as sla
from apps.sla.models import TicketSLA
from apps.tickets import services as ts
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, first_name=username.title(),
                                    last_name="Example", **kw)
    user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


def local(*args):
    return timezone.make_aware(datetime(*args))


# ------------------------------------------------------------------ previous implementations (reference only)
def old_compliance(user, days, now):
    since = now - timedelta(days=days)
    visible = ts.visible_tickets(user).values("pk")
    rows = {p: {"priority": p, "label": Ticket.Priority(p).label, "resolved": 0, "resolution_ok": 0, "responded": 0,
                "response_ok": 0} for p in Ticket.Priority.values}
    for s in TicketSLA.objects.filter(ticket__in=visible).select_related("ticket"):
        row = rows[s.ticket.priority]
        if s.responded_at and s.responded_at >= since:
            row["responded"] += 1
            row["response_ok"] += 0 if s.response_breached else 1
        if s.resolution_met_at and s.resolution_met_at >= since:
            row["resolved"] += 1
            row["resolution_ok"] += 0 if s.resolution_breached else 1
    out = []
    for p in (Ticket.Priority.CRITICAL, Ticket.Priority.HIGH, Ticket.Priority.MEDIUM, Ticket.Priority.LOW):
        row = rows[p]
        row["resolution_pct"] = round(row["resolution_ok"] * 100 / row["resolved"]) if row["resolved"] else None
        row["response_pct"] = round(row["response_ok"] * 100 / row["responded"]) if row["responded"] else None
        out.append(row)
    return out


def old_period_counts(user, f, start, end, mode):
    base = reports.base_tickets(user, f)
    window = Q(created_at__gte=start, created_at__lt=end) | Q(resolved_at__gte=start, resolved_at__lt=end) | \
        Q(closed_at__gte=start, closed_at__lt=end)
    created, resolved, closed, hours, breaches = Counter(), Counter(), Counter(), defaultdict(list), Counter()
    for t in list(base.filter(window)):
        if start <= t.created_at < end:
            created[reports._bucket(t.created_at, mode)] += 1
        if t.resolved_at and start <= t.resolved_at < end:
            k = reports._bucket(t.resolved_at, mode)
            resolved[k] += 1
            hours[k].append(reports.resolution_hours(t))
        if t.closed_at and start <= t.closed_at < end:
            closed[reports._bucket(t.closed_at, mode)] += 1
    for s in TicketSLA.objects.filter(ticket__in=base.values("pk")).filter(
            Q(response_breached_at__gte=start, response_breached_at__lt=end) |
            Q(resolution_breached_at__gte=start, resolution_breached_at__lt=end)):
        for when in (s.response_breached_at, s.resolution_breached_at):
            if when and start <= when < end:
                breaches[reports._bucket(when, mode)] += 1
    return created, resolved, closed, hours, breaches


class World(TestCase):
    """About 60 tickets from two requesters, some under a vendor, with varied dates and SLA outcomes."""

    @classmethod
    def setUpTestData(cls):
        cls.vendor = Vendor.objects.create(name="Acme Software", status="active")
        cls.admin = make_user("ada", "System Administrator")
        cls.manager = make_user("mira", "Ticket Manager")
        cls.requester = make_user("rafi", "Requester")
        cls.requester2 = make_user("rina", "Requester")
        cls.vuser = make_user("vik", "Vendor User", vendor=cls.vendor)
        cls.cat = Category.objects.create(name="Example category")
        rng = random.Random(20261213)
        priorities = list(Ticket.Priority.values)
        cls.now = local(2026, 12, 13, 12, 0)
        since30 = cls.now - timedelta(days=30)
        boundary_times = [since30, since30 - timedelta(seconds=1), since30 + timedelta(seconds=1),
                          local(2026, 1, 1, 0, 0), local(2025, 12, 31, 23, 59, 59), local(2026, 3, 31, 23, 59, 59),
                          local(2026, 4, 1, 0, 0)]
        for i in range(60):
            requester = cls.requester if i % 3 else cls.requester2
            t = ts.create_ticket(actor=requester, requester=requester, title=f"Example {i}", description="Example.",
                                 category=cls.cat, priority=priorities[i % len(priorities)])
            created = local(2025, 6, 1) + timedelta(hours=rng.randint(0, 13000))
            resolved = closed = None
            if i % 4:
                resolved = created + timedelta(hours=rng.randint(0, 900))
            if i % 4 == 3:
                resolved = created - timedelta(hours=1)  # bad data: resolved before created (no hours)
            if resolved and i % 2:
                closed = resolved + timedelta(hours=rng.randint(0, 200))
            if i < len(boundary_times):
                created = boundary_times[i]
            Ticket.objects.filter(pk=t.pk).update(created_at=created, resolved_at=resolved, closed_at=closed,
                                                  vendor=cls.vendor if i % 5 == 0 else None)
            responded = None if i % 7 == 0 else (boundary_times[i % len(boundary_times)] if i % 6 == 0
                                                  else cls.now - timedelta(hours=rng.randint(0, 2000)))
            met = None if i % 3 == 0 else cls.now - timedelta(hours=rng.randint(0, 2000))
            TicketSLA.objects.filter(ticket_id=t.pk).update(
                responded_at=responded, resolution_met_at=met,
                response_breached=bool(i % 2), resolution_breached=(i % 5 == 1),
                response_breached_at=(cls.now - timedelta(hours=rng.randint(0, 9000))) if i % 2 else None,
                resolution_breached_at=(local(2026, 1, 1) if i % 9 == 0 else
                                        cls.now - timedelta(hours=rng.randint(0, 9000))) if i % 5 == 1 else None)

    def users(self):
        return [self.admin, self.manager, self.requester, self.requester2, self.vuser]


class ComplianceEquivalenceTests(World):
    def test_same_figures_as_previous_implementation(self):
        self.assertEqual(TicketSLA.objects.count(), 60)
        for user in self.users():
            for days in (7, 30, 90, 3650):
                with self.subTest(user=user.username, days=days):
                    self.assertEqual(sla.compliance(user, days, self.now), old_compliance(user, days, self.now))

    def test_data_set_exercises_every_branch(self):
        rows = sla.compliance(self.admin, 30, self.now)
        self.assertTrue(any(r["responded"] and r["response_ok"] < r["responded"] for r in rows))
        self.assertTrue(any(r["resolved"] and r["resolution_ok"] == r["resolved"] for r in rows))
        self.assertTrue(all(r["priority"] for r in rows))

    def test_period_start_is_inclusive(self):
        since = self.now - timedelta(days=30)
        TicketSLA.objects.filter(pk__in=TicketSLA.objects.order_by("pk").values("pk")[:3]).update(responded_at=since)
        exact = TicketSLA.objects.filter(responded_at=since).count()
        self.assertEqual(exact, 3)
        before = sum(r["responded"] for r in sla.compliance(self.admin, 30, self.now))
        TicketSLA.objects.filter(responded_at=since).update(responded_at=since - timedelta(seconds=1))
        after = sum(r["responded"] for r in sla.compliance(self.admin, 30, self.now))
        self.assertEqual(before - after, exact)

    def test_two_queries_whatever_the_data_size(self):
        sla.compliance(self.admin, 30, self.now)  # loads the user's permissions once (cached on the user)
        with CaptureQueriesContext(connection) as ctx:
            sla.compliance(self.admin, 30, self.now)
        self.assertEqual(len(ctx), 2)


class PeriodReportEquivalenceTests(World):
    def expected_rows(self, user, f, mode):
        result = reports.period_report(user, f)
        if mode == "monthly":
            year = f.year
            start, end = reports._start(datetime(year, 1, 1).date()), reports._start(datetime(year + 1, 1, 1).date())
            keys = [(year, m) for m in range(1, 13)]
        else:
            first_year = int(result.sections[0].rows[0][0])
            this_year = timezone.localdate().year
            start, end = reports._start(datetime(first_year, 1, 1).date()), reports._start(datetime(this_year + 1, 1, 1).date())
            keys = list(range(first_year, this_year + 1))
        created, resolved, closed, hours, breaches = old_period_counts(user, f, start, end, mode)
        show_sla = reports.can_see_sla(user)
        rows = []
        for k in keys:
            row = [created[k], resolved[k], closed[k], reports.average(hours[k])]
            if show_sla:
                row.append(breaches[k])
            rows.append(row)
        return [r[1:] for r in result.sections[0].rows], rows, result

    def test_monthly_matches_previous_implementation(self):
        for user in self.users():
            for year in (2025, 2026):
                with self.subTest(user=user.username, year=year):
                    got, expected, _ = self.expected_rows(user, ReportFilters(year=year, mode="monthly"), "monthly")
                    self.assertEqual(got, expected)

    def test_yearly_matches_previous_implementation(self):
        for user in self.users():
            with self.subTest(user=user.username):
                got, expected, _ = self.expected_rows(user, ReportFilters(mode="yearly"), "yearly")
                self.assertEqual(got, expected)

    def test_filters_still_apply(self):
        f = ReportFilters(year=2026, mode="monthly", vendor=self.vendor)
        got, expected, _ = self.expected_rows(self.admin, f, "monthly")
        self.assertEqual(got, expected)
        f = ReportFilters(year=2026, mode="monthly", priority=Ticket.Priority.HIGH)
        got, expected, _ = self.expected_rows(self.manager, f, "monthly")
        self.assertEqual(got, expected)

    def test_month_boundaries_use_local_time(self):
        got, _, _ = self.expected_rows(self.admin, ReportFilters(year=2026, mode="monthly"), "monthly")
        jan_created = Ticket.objects.filter(created_at__gte=local(2026, 1, 1), created_at__lt=local(2026, 2, 1)).count()
        self.assertEqual(got[0][0], jan_created)
        self.assertGreater(jan_created, 0)

    def test_query_count_does_not_grow_with_tickets(self):
        f = ReportFilters(year=2026, mode="monthly")
        reports.period_report(self.admin, f)  # loads the user's permissions once (cached on the user)
        with CaptureQueriesContext(connection) as before:
            reports.period_report(self.admin, f)
        for i in range(15):
            ts.create_ticket(actor=self.requester, requester=self.requester, title=f"More {i}", description="Example.",
                             category=self.cat)
        with CaptureQueriesContext(connection) as after:
            reports.period_report(self.admin, f)
        self.assertEqual(len(before), len(after))


class PageQueryBudgetTests(TestCase):
    """The number of database queries per page must not depend on how many tickets there are (no N+1), and must
    stay within the budget measured in Dec 2026 (audit TEST-001). Raise a budget only with a reason."""

    BUDGETS = {  # (user, url name) -> maximum queries (= the count measured in Dec 2026)
        ("admin", "dashboard:home"): 26,
        ("manager", "dashboard:home"): 26,
        ("support", "dashboard:home"): 24,
        ("requester", "dashboard:home"): 18,
        ("vuser", "dashboard:home"): 28,
        ("admin", "tickets:ticket_list"): 21,  # Dec 2026, phase G5: +2 (pauses, holidays) for "at risk" in working time; was 19
        ("requester", "tickets:ticket_list"): 16,
        ("admin", "tickets:ticket_detail"): 30,
        ("admin", "sla:overview"): 21,
        ("admin", "reports:detail"): 16,
    }

    @classmethod
    def setUpTestData(cls):
        cls.vendor = Vendor.objects.create(name="Acme Software", status="active")
        cls.people = {"admin": make_user("ada", "System Administrator"), "manager": make_user("mira", "Ticket Manager"),
                      "support": make_user("sami", "Support Staff"), "requester": make_user("rafi", "Requester"),
                      "vuser": make_user("vik", "Vendor User", vendor=cls.vendor)}
        cls.cat = Category.objects.create(name="Example category")
        cls.first = cls.add_tickets(1)[0]

    @classmethod
    def add_tickets(cls, n):
        made = []
        for i in range(n):
            t = ts.create_ticket(actor=cls.people["requester"], requester=cls.people["requester"], title=f"Example {i}",
                                 description="Example.", category=cls.cat)
            Ticket.objects.filter(pk=t.pk).update(vendor=cls.vendor)  # visible to the vendor user too
            ts.add_comment(ticket=t, author=cls.people["requester"], body="Example comment.")
            made.append(t)
        return made

    def url(self, name):
        if name == "tickets:ticket_detail":
            return reverse(name, args=[self.first.pk])
        if name == "reports:detail":
            return reverse(name, args=["periods"])
        return reverse(name)

    def count(self, who, name):
        self.client.force_login(self.people[who])
        url = self.url(name)
        self.assertEqual(self.client.get(url).status_code, 200, url)  # warm-up (session, caches)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        return len(ctx)

    def test_budgets_and_no_growth(self):
        small = {key: self.count(*key) for key in self.BUDGETS}
        self.add_tickets(20)
        for key, budget in self.BUDGETS.items():
            with self.subTest(page=key):
                large = self.count(*key)
                self.assertLessEqual(large, budget)
                self.assertEqual(large, small[key], f"{key}: {small[key]} queries with 1 ticket, {large} with 21")
