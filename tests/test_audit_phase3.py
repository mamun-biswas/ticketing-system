"""Production-readiness audit 16 Dec 2026, remediation phase 3 (owner approval 16 Dec 2026, decisions D1-D3).
Invented data only. Every optimisation is compared with a copy of the previous implementation.

LT-08: `Ticket.priority_rank` (stored by the database, indexed) for the priority sort; ticket list pages for see-all
       staff loaded in two steps (ids, then rows) - same tickets, same order.
D1:    SLA overview reads only the clock's columns and computes due dates only for the rows shown - same figures.
D3:    audit log text search covers the last 90 days by default; "All time" and own dates search everything.
LT-07: reports read only the SLA fields they use; monthly/yearly buckets by comparison instead of conversion.
"""
import random
import zoneinfo
from collections import Counter
from datetime import date, datetime, timedelta
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Case, IntegerField, Value, When
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import AuditLog
from apps.audit_logs.services import log_action
from apps.reports import base as report_base
from apps.reports import services as reports
from apps.sla import services as sla
from apps.sla.models import TicketSLA
from apps.tickets import services as ts
from apps.tickets.models import Ticket
from tests.test_phase6 import World, cat

User = get_user_model()
OLD_RANK = Case(When(priority="critical", then=Value(0)), When(priority="high", then=Value(1)),
                When(priority="medium", then=Value(2)), default=Value(3), output_field=IntegerField())


def at(moment):
    return mock.patch("django.utils.timezone.now", return_value=moment)


# ====================================================================== LT-08
class PrioritySortTests(World):
    def setUp(self):
        super().setUp()
        rnd = random.Random(3)
        base = timezone.now() - timedelta(days=10)
        for i in range(45):
            with at(base + timedelta(minutes=rnd.randint(0, 9000))):
                ts.create_ticket(actor=self.req, requester=self.req, title=f"Example {i}", description="d",
                                 category=cat(), priority=rnd.choice(["low", "medium", "high", "critical"]))

    def test_stored_rank_always_matches_the_priority(self):
        self.assertFalse(Ticket.objects.annotate(old=OLD_RANK).exclude(priority_rank=OLD_RANK).exists())
        Ticket.objects.filter(priority="low").update(priority="critical")  # also for updates outside the models
        t = Ticket.objects.first()
        t.priority = "high"
        t.save()
        self.assertFalse(Ticket.objects.annotate(old=OLD_RANK).exclude(priority_rank=OLD_RANK).exists())
        self.assertEqual(Ticket.objects.get(pk=t.pk).priority_rank, 1)

    def page_ids(self, user, **params):
        self.client.force_login(user)
        response = self.client.get(reverse("tickets:ticket_list"), params)
        self.assertEqual(response.status_code, 200)
        return [t.pk for t in response.context["tickets"]]

    def previous_ids(self, user, order, page=1, per_page=20):
        qs = ts.visible_tickets(user).annotate(rank=OLD_RANK).order_by(*[f.replace("priority_rank", "rank") for f in order])
        return [t.pk for t in qs[(page - 1) * per_page: page * per_page]]

    def test_same_tickets_in_the_same_order_as_before(self):
        cases = [("priority", ("priority_rank", "-created_at")), ("-priority", ("-priority_rank", "created_at")),
                 ("-created", ("-created_at", "-id")), ("created", ("created_at", "id")), ("title", ("title",)),
                 ("-status", ("-status", "created_at"))]
        for user in (self.tm, self.sup, self.req):
            for sort, order in cases:
                for page in (1, 2, 3):
                    with self.subTest(user=user.username, sort=sort, page=page):
                        self.assertEqual(self.page_ids(user, sort=sort, page=page), self.previous_ids(user, order, page))

    def test_filters_and_page_size_keep_working(self):
        got = self.page_ids(self.tm, sort="priority", priority="high", per_page=10)
        self.assertEqual(got, [t.pk for t in Ticket.objects.filter(priority="high").order_by("-created_at")[:10]])

    def test_one_extra_query_only_for_staff_who_see_everything(self):
        def count(user):
            self.client.force_login(user)
            self.client.get(reverse("tickets:ticket_list"), {"sort": "priority"})
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(reverse("tickets:ticket_list"), {"sort": "priority"})
            return ctx.captured_queries
        staff = count(self.tm)
        self.assertTrue(any("tickets_ticket" in q["sql"] and "IN (" in q["sql"] for q in staff))  # rows by id
        id_query = next(q["sql"] for q in staff if q["sql"].startswith('SELECT "tickets_ticket"."id" AS "pk" FROM'))
        self.assertNotIn("JOIN", id_query.upper())  # the page's ids come from the ticket table alone

    @skipUnless(connection.vendor == "sqlite", "SQLite query plan")
    def test_priority_page_uses_the_index_on_sqlite(self):
        qs = ts.visible_tickets(self.tm).order_by("priority_rank", "-created_at")[:20].values_list("pk", flat=True)
        sql, params = qs.query.sql_with_params()
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + sql, params)
            plan = " ".join(row[-1] for row in cursor.fetchall())
        self.assertIn("ticket_priority_rank_idx", plan)
        self.assertNotIn("TEMP B-TREE", plan)


# ====================================================================== D1
def previous_overview(user, now=None, limit=50):
    """`sla.services.overview` before D1 (copied)."""
    now = now or timezone.now()
    cache, counts, attention = {}, Counter(), []
    slas = sla.active_slas(user).select_related(None).select_related("policy__calendar").prefetch_related(None).order_by("pk")
    for item in sla.with_pauses(slas):
        status = sla.evaluate(item, now, cache)
        state = status.worst_open_state
        counts[state] += 1
        if state in ("breached", "at_risk"):
            attention.append((item, status, state))
    attention.sort(key=lambda row: (sla.STATE_ORDER[row[2]], -max(m.percent for m in row[1].metrics if m.is_open)))
    shown = attention[:limit]
    if shown:
        full = (TicketSLA.objects.select_related("ticket__requester", "ticket__assignee__vendor", "ticket__vendor",
                                                 "policy__calendar").in_bulk([s.pk for s, _, _ in shown]))
        shown = [(full.get(s.pk, s), status, state) for s, status, state in shown]
    return {"counts": dict(counts), "total": sum(counts.values()), "attention": shown, "attention_total": len(attention)}


def flat(result):
    return (result["counts"], result["total"], result["attention_total"],
            [(s.pk, state, status.response, status.resolution, status.is_paused) for s, status, state in result["attention"]])


class SLAOverviewTests(World):
    def setUp(self):
        super().setUp()
        rnd = random.Random(5)
        start = timezone.now() - timedelta(days=12)
        for i in range(40):
            with at(start + timedelta(hours=rnd.randint(0, 280))):
                t = ts.create_ticket(actor=self.req, requester=self.req, title=f"Example {i}", description="d",
                                     category=cat(), priority=rnd.choice(["low", "medium", "high", "critical"]))
            if i % 4 == 0:
                ts.assign_ticket(ticket=Ticket.objects.get(pk=t.pk), actor=self.tm, assignee=self.sup, vendor=None)
                ts.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=self.sup, new_status="pending")
            if i % 7 == 0:
                ts.assign_ticket(ticket=Ticket.objects.get(pk=t.pk), actor=self.tm, assignee=self.v1, vendor=self.acme)

    def test_same_figures_rows_and_order_as_before(self):
        for moment in (timezone.now(), timezone.now() + timedelta(days=3)):
            for user in (self.tm, self.adm, self.sup, self.v1):
                for limit in (50, 5, 1):
                    with self.subTest(user=user.username, limit=limit):
                        self.assertEqual(flat(sla.overview(user, now=moment, limit=limit)),
                                         flat(previous_overview(user, now=moment, limit=limit)))
        self.assertGreater(sla.overview(self.tm)["total"], 30)

    def test_due_dates_only_skip_work_not_results(self):
        now = timezone.now()
        for item in TicketSLA.objects.select_related("policy__calendar"):
            full, quick = sla.evaluate(item, now), sla.evaluate(item, now, with_due=False)
            for a, b in zip(full.metrics, quick.metrics):
                self.assertEqual((a.state, a.elapsed_seconds, a.percent, a.completed_at),
                                 (b.state, b.elapsed_seconds, b.percent, b.completed_at))
                self.assertIsNone(b.due_at)

    def test_shown_rows_have_their_due_dates(self):
        rows = sla.overview(self.tm, now=timezone.now() + timedelta(days=5))["attention"]
        self.assertTrue(rows)
        self.assertTrue(all(any(m.due_at for m in status.metrics if m.is_open) for _, status, _ in rows))

    def test_queries_do_not_grow_with_running_slas(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                sla.overview(self.tm)
            return len(ctx)
        sla.overview(self.tm)  # the user's permissions are read (and kept) on the first call
        before = count()
        for i in range(10):
            ts.create_ticket(actor=self.req, requester=self.req, title=f"More {i}", description="d", category=cat())
        self.assertEqual(count(), before)


# ====================================================================== D3
class AuditSearchRangeTests(World):
    def setUp(self):
        super().setUp()
        now = timezone.now()
        with at(now - timedelta(days=120)):
            self.old = log_action(actor=self.adm, action="update", object_repr="Example printer old")
        # the first moment of the last 90 calendar days (was "89 days 12 hours ago", which is a day too early before noon)
        first_day = timezone.localdate(now) - timedelta(days=89)
        with at(timezone.make_aware(datetime.combine(first_day, datetime.min.time()))):
            self.edge = log_action(actor=self.adm, action="update", object_repr="Example printer edge")
        with at(now - timedelta(days=5)):
            self.recent = log_action(actor=self.adm, action="update", object_repr="Example printer recent")
        self.client.force_login(self.adm)

    def shown(self, **params):
        response = self.client.get(reverse("audit_logs:log_list"), params)
        self.assertEqual(response.status_code, 200)
        return response, {log.pk for log in response.context["logs"]}

    def test_search_defaults_to_the_last_90_days_and_says_so(self):
        response, ids = self.shown(q="printer")
        self.assertEqual(ids, {self.edge.pk, self.recent.pk})
        page = response.content.decode()
        self.assertIn("Last 90 days", page)
        start = timezone.localdate() - timedelta(days=89)
        self.assertIn(start.strftime("%d %b %Y"), page)
        self.assertIn("range=all", page)  # the "Search all time" link

    def test_all_time_and_own_dates_search_everything(self):
        response, ids = self.shown(q="printer", range="all")
        self.assertEqual(ids, {self.old.pk, self.edge.pk, self.recent.pk})
        self.assertIn("All time", response.content.decode())
        self.assertIn('name="range" value="all"', response.content.decode())  # stays on all time when refined
        old_day = timezone.localdate(self.old.created_at)
        response, ids = self.shown(q="printer", date_from=old_day.isoformat(), date_to=old_day.isoformat())
        self.assertEqual(ids, {self.old.pk})
        self.assertIn("chosen dates", response.content.decode())

    def test_browsing_and_record_history_still_show_everything(self):
        _, ids = self.shown()
        self.assertTrue({self.old.pk, self.edge.pk, self.recent.pk} <= ids)
        response, _ = self.shown(action="update")
        self.assertIn("All time", response.content.decode())

    def test_nothing_is_deleted_or_hidden_for_good(self):
        before = AuditLog.objects.count()
        self.shown(q="printer")
        self.assertEqual(AuditLog.objects.count(), before)
        self.assertTrue(AuditLog.objects.filter(pk=self.old.pk).exists())
        self.assertEqual(self.client.get(reverse("audit_logs:log_detail", args=[self.old.pk])).status_code, 200)

    def test_nothing_found_offers_all_time(self):
        response, ids = self.shown(q="Example printer old")
        self.assertEqual(ids, set())
        page = response.content.decode()
        self.assertIn("No audit entries match your filters", page)
        self.assertIn("Search all time", page)


# ====================================================================== LT-07
class ReportBucketTests(TestCase):
    def check_zone(self, zone):
        with override_settings(TIME_ZONE=zone), timezone.override(zoneinfo.ZoneInfo(zone)):
            for mode, keys in (("monthly", [(2030, m) for m in range(1, 13)]), ("yearly", list(range(2025, 2031)))):
                buckets = reports._Buckets(keys, mode)
                start = buckets.starts[0]
                end = reports._start(date(2031, 1, 1))
                rnd = random.Random(9)
                moments = [start, end - timedelta(microseconds=1)]
                for s in buckets.starts:  # around every local boundary
                    moments += [s - timedelta(seconds=1), s, s + timedelta(seconds=1)]
                moments += [start + timedelta(seconds=rnd.randint(0, int((end - start).total_seconds()) - 1))
                            for _ in range(2000)]
                for moment in moments:
                    if start <= moment < end:
                        self.assertEqual(buckets(moment), reports._bucket(moment, mode), (zone, mode, moment))

    def test_same_buckets_as_the_time_zone_conversion(self):
        for zone in ("Asia/Dhaka", "UTC", "Europe/London", "America/New_York"):
            self.check_zone(zone)


class ReportSLATests(World):
    def test_sla_map_reads_only_what_reports_use(self):
        t = ts.create_ticket(actor=self.req, requester=self.req, title="Example", description="d", category=cat())
        loaded = report_base.sla_map([t.pk])[t.pk]
        self.assertEqual(set(loaded.get_deferred_fields()) & set(report_base.SLA_REPORT_FIELDS), set())
        with CaptureQueriesContext(connection) as ctx:
            report_base.sla_breached(loaded)
            _ = loaded.resolution_met_at
        self.assertEqual(len(ctx), 0)

    def test_sla_report_figures_unchanged(self):
        for i in range(12):
            t = ts.create_ticket(actor=self.req, requester=self.req, title=f"Example {i}", description="d", category=cat(),
                                 priority=["low", "medium", "high", "critical"][i % 4])
            if i % 3 == 0:
                TicketSLA.objects.filter(ticket=t).update(response_breached=True, responded_at=timezone.now())
            if i % 5 == 0:
                TicketSLA.objects.filter(ticket=t).update(resolution_met_at=timezone.now())
        result = reports.sla_report(self.adm, report_base.ReportFilters())
        full = list(TicketSLA.objects.select_related("ticket", "ticket__vendor"))
        self.assertEqual(result.sections[0].totals, ["All", *reports._sla_row(full)])
