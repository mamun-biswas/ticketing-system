"""Faster SLA figures (technical audit PERF-004, Dec 2026).

* `WorkClock.seconds_between` counts whole working days instead of walking every day: compared with the previous
  day-by-day loop (identical for whole-second moments) and with an exact reference (always identical; the previous
  float sum could be 1 s off when moments had fractions of a second).
* `overview()` evaluates every running SLA with only what the clock needs and loads ticket/people/vendor for the rows
  it returns; `quick_state_counts()` reads only the fields `quick_state` uses. Both are compared with the previous
  implementations on a varied set of tickets. Invented data only.
"""
import random
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.dashboard import services as ds
from apps.sla import services as sla
from apps.sla.clock import WorkClock
from apps.sla.models import TicketSLA, TicketSLAPause
from apps.tickets import services as ts
from apps.tickets.models import Category, Ticket

User = get_user_model()
PW = "Str0ng-Test-Pass!"
UTC = ZoneInfo("UTC")


# ------------------------------------------------------------------ previous implementations (reference only)
def old_seconds_between(clock, a, b):
    """The day-by-day loop used before PERF-004."""
    if b <= a:
        return 0
    if clock.always:
        return int((b - a).total_seconds())
    a_local, b_local = a.astimezone(clock.tz), b.astimezone(clock.tz)
    total, day, last = 0.0, a_local.date(), b_local.date()
    while day <= last:
        if clock._is_working(day):
            opens, closes = clock._window(day)
            begin, finish = max(a_local, opens), min(b_local, closes)
            if finish > begin:
                total += (finish - begin).total_seconds()
        day += timedelta(days=1)
    return int(total)


def exact_seconds_between(clock, a, b):
    """Same walk with exact time arithmetic (no float sum)."""
    if b <= a:
        return 0
    a_local, b_local = a.astimezone(clock.tz), b.astimezone(clock.tz)
    total, day = timedelta(0), a_local.date()
    while day <= b_local.date():
        if clock._is_working(day):
            opens, closes = clock._window(day)
            begin, finish = max(a_local, opens), min(b_local, closes)
            if finish > begin:
                total += finish - begin
        day += timedelta(days=1)
    return int(total.total_seconds())


def old_overview(user, now, limit=50):
    cache, counts, attention = {}, Counter(), []
    for s in sla.active_slas(user):
        status = sla.evaluate(s, now, cache)
        state = status.worst_open_state
        counts[state] += 1
        if state in ("breached", "at_risk"):
            attention.append((s, status, state))
    attention.sort(key=lambda row: (sla.STATE_ORDER[row[2]], -max(m.percent for m in row[1].metrics if m.is_open)))
    return {"counts": dict(counts), "total": sum(counts.values()), "attention": attention[:limit],
            "attention_total": len(attention)}


def random_clock(rng):
    tz = ZoneInfo(rng.choice(["Asia/Dhaka", "Europe/London", "America/New_York"]))  # the last two change clocks (DST)
    weekdays = sorted(rng.sample(range(7), rng.randint(1, 7)))
    start_hour = rng.randint(0, 20)
    start, end = time(start_hour, rng.choice([0, 15, 30])), time(rng.randint(start_hour + 1, 23), rng.choice([0, 45]))
    base = date(2025, 1, 1) + timedelta(days=rng.randint(0, 700))
    holidays = {base + timedelta(days=rng.randint(-20, 450)) for _ in range(rng.randint(0, 30))}
    return WorkClock(weekdays, start, end, holidays, tz), base


class WorkClockTests(SimpleTestCase):
    def test_same_as_previous_loop_for_whole_seconds(self):
        rng = random.Random(20261213)
        for _ in range(4000):
            clock, base = random_clock(rng)
            a = datetime.combine(base, time(0), tzinfo=UTC) + timedelta(seconds=rng.randint(0, 3 * 86400))
            b = a + timedelta(seconds=rng.randint(-7200, 86400 * rng.choice([1, 2, 9, 45, 400])))
            self.assertEqual(clock.seconds_between(a, b), old_seconds_between(clock, a, b), (clock.weekdays, a, b))

    def test_exact_for_fractions_of_a_second(self):
        rng = random.Random(7)
        for _ in range(3000):
            clock, base = random_clock(rng)
            a = datetime.combine(base, time(0), tzinfo=UTC) + timedelta(seconds=rng.randint(0, 3 * 86400),
                                                                          microseconds=rng.randint(0, 999999))
            b = a + timedelta(seconds=rng.randint(-7200, 86400 * rng.choice([1, 9, 400])), microseconds=rng.randint(0, 999999))
            new = clock.seconds_between(a, b)
            self.assertEqual(new, exact_seconds_between(clock, a, b))
            self.assertLessEqual(abs(new - old_seconds_between(clock, a, b)), 1)

    def test_edges(self):
        tz = ZoneInfo("Asia/Dhaka")
        office = WorkClock({6, 0, 1, 2, 3}, time(9), time(17), {date(2030, 3, 5)}, tz)  # Sun-Thu, Tue 5 Mar is a holiday
        at = lambda d, h, m=0: datetime(2030, 3, d, h, m, tzinfo=tz)  # noqa: E731 - 3 Mar 2030 is a Sunday
        self.assertEqual(office.seconds_between(at(3, 10), at(3, 10)), 0)
        self.assertEqual(office.seconds_between(at(3, 12), at(3, 10)), 0)
        self.assertEqual(office.seconds_between(at(3, 8), at(3, 18)), 8 * 3600)          # one full day
        self.assertEqual(office.seconds_between(at(3, 16), at(4, 10)), 2 * 3600)         # evening to next morning
        self.assertEqual(office.seconds_between(at(4, 9), at(6, 9)), 8 * 3600)           # holiday skipped
        self.assertEqual(office.seconds_between(at(7, 16), at(10, 10)), 2 * 3600)        # weekend (Fri, Sat) skipped
        self.assertEqual(office.seconds_between(at(3, 9), at(31, 17)), 20 * 8 * 3600)    # 21 working days - 1 holiday
        self.assertEqual(WorkClock().seconds_between(at(3, 9), at(4, 9)), 86400)         # 24x7

    def test_long_spans_take_two_partial_days(self):
        clock = WorkClock({0, 1, 2, 3, 4}, time(9), time(17), {date(2026, 12, 25)}, ZoneInfo("Asia/Dhaka"))
        a = datetime(2020, 1, 1, 10, tzinfo=UTC)
        b = datetime(2030, 1, 1, 10, tzinfo=UTC)
        with mock.patch.object(WorkClock, "_window", autospec=True, side_effect=WorkClock._window) as window:
            result = clock.seconds_between(a, b)
        self.assertLessEqual(window.call_count, 2)  # was one call per working day (about 2,600)
        self.assertEqual(result, old_seconds_between(clock, a, b))

    def test_working_days_matches_counting_one_by_one(self):
        rng = random.Random(3)
        for _ in range(500):
            clock, base = random_clock(rng)
            first = base + timedelta(days=rng.randint(-5, 30))
            last = first + timedelta(days=rng.randint(-3, 500))
            expected = sum(1 for i in range((last - first).days + 1) if clock._is_working(first + timedelta(days=i)))
            self.assertEqual(clock._working_days(first, last), max(expected, 0))


@contextmanager
def frozen(when):
    with mock.patch("django.utils.timezone.now", return_value=when):
        yield


class FiguresTests(TestCase):
    """About 40 running SLAs: every priority, pauses (pending), responded, breached flags, old and new tickets."""

    @classmethod
    def setUpTestData(cls):
        def make(username, role, **kw):
            user = User.objects.create_user(username, email=f"{username}@example.test", password=PW,
                                            first_name=username.title(), last_name="Example", **kw)
            user.groups.add(Group.objects.get(name=role))
            return User.objects.get(pk=user.pk)
        cls.admin = make("ada", "System Administrator")
        cls.support = make("sami", "Support Staff")
        cls.requester = make("rafi", "Requester")
        cls.requester2 = make("rina", "Requester")
        cat = Category.objects.get(name="Software issue", parent__isnull=True)
        rng = random.Random(42)
        cls.now = datetime(2030, 3, 20, 11, 30, tzinfo=timezone.get_current_timezone())
        priorities = list(Ticket.Priority.values)
        for i in range(40):
            requester = cls.requester if i % 3 else cls.requester2
            created = cls.now - timedelta(hours=rng.randint(1, 24 * 60))
            with frozen(created):
                t = ts.create_ticket(actor=requester, requester=requester, title=f"Example {i}", description="Example.",
                                     category=cat, priority=priorities[i % 4])
            if i % 5 == 0:
                with frozen(created + timedelta(hours=2)):
                    ts.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=cls.support, new_status=Ticket.Status.PENDING)
                if i % 10 == 0:
                    with frozen(created + timedelta(hours=30)):
                        ts.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=cls.support,
                                         new_status=Ticket.Status.IN_PROGRESS)
            if i % 7 == 0:
                TicketSLA.objects.filter(ticket=t).update(responded_at=created + timedelta(minutes=30))
            if i % 9 == 0:
                TicketSLA.objects.filter(ticket=t).update(response_breached=True)
        with frozen(cls.now):
            for s in TicketSLA.objects.all():
                sla.refresh(s, cls.now)  # stored due dates for quick_state
        cls.users = [cls.admin, cls.support, cls.requester, cls.requester2]

    def test_data_set_is_varied(self):
        self.assertTrue(TicketSLAPause.objects.exists())
        states = Counter(sla.overview(self.admin, now=self.now)["counts"])
        self.assertGreaterEqual(len(states), 3)

    def test_overview_same_as_previous_implementation(self):
        for user in self.users:
            for offset in (timedelta(0), timedelta(days=-20), timedelta(days=2, hours=3)):
                now = self.now + offset
                for limit in (5, 50):
                    with self.subTest(user=user.username, offset=offset, limit=limit):
                        new, old = sla.overview(user, now=now, limit=limit), old_overview(user, now, limit)
                        self.assertEqual({k: new[k] for k in ("counts", "total", "attention_total")},
                                         {k: old[k] for k in ("counts", "total", "attention_total")})
                        key = lambda rows: sorted((s.pk, state, [round(m.percent, 9) for m in st.metrics],  # noqa: E731
                                                   [m.due_at for m in st.metrics]) for s, st, state in rows)
                        if old["attention_total"] <= limit:  # (ties at the cut-off may be chosen differently)
                            self.assertEqual(key(new["attention"]), key(old["attention"]))
                        self.assertEqual([r[2] for r in new["attention"]], [r[2] for r in old["attention"]])

    def test_rows_shown_have_ticket_people_and_vendor_loaded(self):
        rows = sla.overview(self.admin, now=self.now, limit=50)["attention"]
        self.assertTrue(rows)
        with CaptureQueriesContext(connection) as ctx:
            for s, _, _ in rows:
                (s.ticket.number, s.ticket.requester.display_name, s.ticket.vendor,
                 s.ticket.assignee and s.ticket.assignee.vendor)
        self.assertEqual(len(ctx), 0)

    def test_overview_queries_do_not_grow_with_rows(self):
        sla.overview(self.admin, now=self.now, limit=1)  # loads the user's permissions once
        with CaptureQueriesContext(connection) as small:
            sla.overview(self.admin, now=self.now, limit=1)
        with CaptureQueriesContext(connection) as large:
            sla.overview(self.admin, now=self.now, limit=50)
        self.assertEqual(len(small), len(large))
        self.assertLessEqual(len(large), 6)

    def test_quick_state_counts_same_as_counting_full_records(self):
        for user in self.users:
            for offset in (timedelta(0), timedelta(days=5)):
                now = self.now + offset
                qs = sla.active_slas(user).filter(ticket__status__in=ds.UNRESOLVED)
                with self.subTest(user=user.username, offset=offset):
                    self.assertEqual(sla.quick_state_counts(qs, now), Counter(sla.quick_state(s, now) for s in qs))

    def test_dashboard_figures_unchanged_shape(self):
        figures = ds.sla_figures(self.admin, self.now)
        expected = Counter(sla.quick_state(s, self.now) for s in
                           sla.active_slas(self.admin).filter(ticket__status__in=ds.UNRESOLVED))
        self.assertEqual((figures["overdue"], figures["at_risk"]), (expected["breached"], expected["at_risk"]))
