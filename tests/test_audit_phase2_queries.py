"""Production-readiness audit 16 Dec 2026, remediation phase 2 (owner approval 16 Dec 2026). Invented data only.

Every change must give exactly the previous results; the previous implementations are copied here and compared.
PERF-008: ticket list "Assignee" filter people for see-all users via EXISTS (no join over every ticket).
LT-06:    dashboard trend counted per local day in the database.
QUERY-010: sign-in lockout reads only this name's events inside the lockout window.
QUERY-009: audit log "record type" list via EXISTS per type.
DB-006:   four redundant foreign-key indexes dropped (the audit content-type index is kept - measured).
"""
import random
from collections import Counter
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.audit_logs import services as audit_services
from apps.audit_logs.forms import AuditLogFilterForm
from apps.audit_logs.models import AuditLog, LoginEvent, LoginHistory
from apps.dashboard import services as dashboard
from apps.notifications.models import Notification
from apps.tickets import services as ts
from apps.tickets.forms import TicketFilterForm, assignee_filter_people
from apps.tickets.models import Ticket, TicketComment, TicketHistory
from tests.test_phase6 import World, cat

User = get_user_model()


def at(moment):
    return mock.patch("django.utils.timezone.now", return_value=moment)


# ====================================================================== PERF-008
def previous_people(visible):
    return list(User.objects.filter(assigned_tickets__in=visible.values("pk")).distinct().order_by("username")
                .select_related("vendor"))


class AssigneeFilterTests(World):
    def setUp(self):
        super().setUp()
        for i, (assignee, vendor) in enumerate([(self.sup, None), (self.tm, None), (self.v1, self.acme), (self.v2, self.other),
                                                 (self.sup, None)]):
            t = ts.create_ticket(actor=self.req, requester=self.req, title=f"Example {i}", description="d", category=cat())
            ts.assign_ticket(ticket=Ticket.objects.get(pk=t.pk), actor=self.tm, assignee=assignee, vendor=vendor)
        ts.create_ticket(actor=self.v1, requester=self.v1, title="Vendor raised", description="d", category=cat())

    def test_same_people_and_labels_for_every_role(self):
        for user in (self.tm, self.adm, self.sup, self.req, self.aud, self.vm, self.v1, self.v1b, self.v2):
            with self.subTest(user=user.username):
                visible = ts.visible_tickets(user)
                self.assertEqual(list(assignee_filter_people(user, visible)), previous_people(visible))
                choices = TicketFilterForm(user=user).fields["assignee"].choices
                expected = [("", "Anyone"), ("me", "Me"), ("none", "Unassigned")] + [
                    (str(u.pk), ts.assignee_label(u)) for u in previous_people(visible)]
                self.assertEqual(list(choices), expected)

    def test_see_all_users_do_not_join_every_ticket(self):
        sql = str(assignee_filter_people(self.tm, ts.visible_tickets(self.tm)).query).upper()
        self.assertIn("EXISTS", sql)
        self.assertNotIn("DISTINCT", sql)
        sql = str(assignee_filter_people(self.v1, ts.visible_tickets(self.v1)).query).upper()
        self.assertIn("DISTINCT", sql)  # restricted users keep the previous (faster for them) form

    def test_without_a_user_everyone_assigned_is_listed(self):
        self.assertEqual(list(assignee_filter_people(None, Ticket.objects.all())), previous_people(Ticket.objects.all()))


# ====================================================================== LT-06
def previous_trend(qs, now, days=dashboard.TREND_DAYS):
    today = timezone.localtime(now).date()
    first = today - timedelta(days=days - 1)
    since = timezone.make_aware(timezone.datetime.combine(first, timezone.datetime.min.time()))
    created = Counter(timezone.localtime(d).date() for d in qs.filter(created_at__gte=since).values_list("created_at", flat=True))
    resolved = Counter(timezone.localtime(d).date() for d in qs.filter(resolved_at__gte=since).values_list("resolved_at", flat=True))
    dates = [first + timedelta(days=i) for i in range(days)]
    return {"type": "bar", "title": f"Last {days} days", "labels": [d.strftime("%d %b") for d in dates],
            "datasets": [{"label": "Created", "data": [created[d] for d in dates]},
                         {"label": "Resolved", "data": [resolved[d] for d in dates]}]}


class TrendTests(World):
    def make(self, created, resolved=None):
        with at(created):
            t = ts.create_ticket(actor=self.req, requester=self.req, title="Example", description="d", category=cat())
        if resolved:
            Ticket.objects.filter(pk=t.pk).update(status="resolved", resolved_at=resolved)
        return t

    def test_local_day_boundaries_match_python(self):
        utc = dt_timezone.utc
        now = datetime(2030, 3, 20, 6, 0, tzinfo=utc)  # 12:00 in Dhaka (UTC+6)
        # 17:59:59 UTC = 23:59:59 Dhaka (one day), 18:00:00 UTC = 00:00 the next Dhaka day; edges of the 30-day range
        moments = [datetime(2030, 3, 10, 17, 59, 59, tzinfo=utc), datetime(2030, 3, 10, 18, 0, 0, tzinfo=utc),
                   datetime(2030, 2, 18, 18, 0, 0, tzinfo=utc), datetime(2030, 2, 18, 17, 59, 59, tzinfo=utc),
                   datetime(2030, 3, 20, 5, 0, tzinfo=utc), datetime(2029, 12, 31, 20, 0, tzinfo=utc)]
        for i, moment in enumerate(moments):
            self.make(moment, resolved=moment + timedelta(hours=i * 7))
        for user in (self.tm, self.req, self.v1):
            qs = ts.visible_tickets(user)
            self.assertEqual(dashboard.trend(qs, now), previous_trend(qs, now), user.username)
        data = dashboard.trend(ts.visible_tickets(self.tm), now)["datasets"][0]["data"]
        self.assertEqual(sum(data), 4)  # the 2029 ticket and the one at 23:59:59 on 18 Feb (local) are outside

    def test_random_history_matches_python(self):
        rnd = random.Random(7)
        now = timezone.now()
        for _ in range(60):
            created = now - timedelta(minutes=rnd.randint(0, 40 * 24 * 60))
            self.make(created, resolved=created + timedelta(minutes=rnd.randint(1, 5000)) if rnd.random() < 0.6 else None)
        qs = ts.visible_tickets(self.tm)
        self.assertEqual(dashboard.trend(qs, now), previous_trend(qs, now))

    @override_settings(TIME_ZONE="UTC")
    def test_follows_the_configured_time_zone(self):
        now = datetime(2030, 3, 20, 12, 0, tzinfo=dt_timezone.utc)
        self.make(datetime(2030, 3, 10, 23, 30, tzinfo=dt_timezone.utc))
        qs = ts.visible_tickets(self.tm)
        self.assertEqual(dashboard.trend(qs, now), previous_trend(qs, now))

    def test_one_row_per_day_comes_back(self):
        now = timezone.now()
        for i in range(12):
            self.make(now - timedelta(hours=i))
        qs = ts.visible_tickets(self.tm)
        with CaptureQueriesContext(connection) as ctx:
            days = dashboard.per_local_day(qs, "created_at", now - timedelta(days=3))
        self.assertEqual(len(ctx), 1)
        self.assertIn("GROUP BY", ctx.captured_queries[0]["sql"].upper())
        self.assertEqual(sum(days.values()), 12)


# ====================================================================== QUERY-010
def previous_lockout_state(username, request=None, now=None):
    """`lockout_state` before QUERY-010 (copied)."""
    from django.conf import settings
    import math
    now = now or timezone.now()
    window = timedelta(minutes=settings.LOGIN_LOCKOUT_MINUTES)
    since = now - window
    failures = LoginHistory.objects.filter(event=LoginEvent.FAILED, created_at__gte=since)
    oldest = None
    name = (username or "").strip()
    if name and settings.LOGIN_FAILURE_LIMIT:
        last_ok = (LoginHistory.objects.filter(event=LoginEvent.LOGIN, username_attempted__iexact=name)
                   .order_by("-created_at").values_list("created_at", flat=True).first())
        by_name = failures.filter(username_attempted__iexact=name)
        if last_ok:
            by_name = by_name.filter(created_at__gt=last_ok)
        times = list(by_name.order_by("-created_at").values_list("created_at", flat=True)[:settings.LOGIN_FAILURE_LIMIT])
        if len(times) >= settings.LOGIN_FAILURE_LIMIT:
            oldest = times[-1]
    ip = audit_services.get_client_ip(request)
    if ip and settings.LOGIN_IP_FAILURE_LIMIT:
        times = list(failures.filter(ip_address=ip).order_by("-created_at")
                     .values_list("created_at", flat=True)[:settings.LOGIN_IP_FAILURE_LIMIT])
        if len(times) >= settings.LOGIN_IP_FAILURE_LIMIT:
            oldest = max(oldest, times[-1]) if oldest else times[-1]
    if oldest is None:
        return False, 0
    left = (oldest + window - now).total_seconds() / 60
    return True, max(1, math.ceil(left))


class LockoutTests(TestCase):
    def event(self, when, event, name, ip="10.0.0.1"):
        request = RequestFactory().post("/accounts/login/", REMOTE_ADDR=ip)
        with at(when):
            audit_services.record_login_event(event=event, request=request, username=name)

    def test_same_decisions_as_before_on_random_histories(self):
        rnd = random.Random(11)
        base = timezone.now() - timedelta(hours=2)
        names = ["anna", "Anna", "bob", "carol"]
        events = [LoginEvent.FAILED] * 5 + [LoginEvent.LOGIN, LoginEvent.LOGOUT, LoginEvent.BLOCKED]
        for _ in range(400):
            self.event(base + timedelta(seconds=rnd.randint(0, 7200)), rnd.choice(events), rnd.choice(names),
                       ip=rnd.choice(["10.0.0.1", "10.0.0.2"]))
        checked = 0
        for minute in range(0, 121, 3):
            now = base + timedelta(minutes=minute)
            for name in names + ["nobody", ""]:
                for ip in ("10.0.0.1", "10.0.0.9"):
                    request = RequestFactory().post("/accounts/login/", REMOTE_ADDR=ip)
                    self.assertEqual(audit_services.lockout_state(name, request, now=now),
                                     previous_lockout_state(name, request, now=now), (minute, name, ip))
                    checked += 1
        self.assertGreater(checked, 400)

    def test_success_just_inside_or_outside_the_window(self):
        now = timezone.now()
        for seconds in (14 * 60 + 59, 15 * 60, 15 * 60 + 1):
            name = f"dina{seconds}"
            self.event(now - timedelta(seconds=seconds), LoginEvent.LOGIN, name)
            for i in range(6):
                self.event(now - timedelta(seconds=i), LoginEvent.FAILED, name)
            self.event(now - timedelta(seconds=seconds + 30), LoginEvent.FAILED, name)  # before the window
            self.assertEqual(audit_services.lockout_state(name, None, now=now),
                             previous_lockout_state(name, None, now=now), seconds)
            self.assertTrue(audit_services.lockout_state(name, None, now=now)[0])

    @skipUnless(connection.vendor == "sqlite", "SQLite query plan")
    def test_uses_the_time_index_on_sqlite(self):
        self.event(timezone.now(), LoginEvent.FAILED, "erin")
        with CaptureQueriesContext(connection) as ctx:
            audit_services.lockout_state("erin", None)
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + ctx.captured_queries[0]["sql"])
            plan = " ".join(row[-1] for row in cursor.fetchall())
        self.assertIn("loginhist_created_idx", plan)


# ====================================================================== QUERY-009
class AuditTypeListTests(World):
    def test_same_types_as_before_without_joining_the_log(self):
        ts.create_ticket(actor=self.req, requester=self.req, title="Example", description="d", category=cat())
        previous = list(ContentType.objects.filter(audit_entries__isnull=False).distinct().order_by("app_label", "model"))
        form = AuditLogFilterForm()
        self.assertEqual(list(form.fields["model"].queryset), previous)
        self.assertTrue(previous)
        sql = str(form.fields["model"].queryset.query).upper()
        self.assertIn("LIMIT 1", sql)  # one entry per type; was EXISTS until phase G2 (section 72), same list
        self.assertNotIn("JOIN", sql)
        self.assertNotIn("DISTINCT", sql)


# ====================================================================== DB-006
class RedundantIndexTests(TestCase):
    def test_dropped_and_kept_indexes(self):
        from apps.audit_logs.models import LoginHistory as LH
        for model, field in ((TicketComment, "ticket"), (TicketHistory, "ticket"), (Notification, "recipient"), (LH, "user")):
            self.assertFalse(model._meta.get_field(field).db_index, model.__name__)
        self.assertTrue(AuditLog._meta.get_field("content_type").db_index)  # kept: filtering by type needs it

    def test_composite_indexes_still_start_with_the_column(self):
        for model, field in ((TicketComment, "ticket"), (TicketHistory, "ticket"), (Notification, "recipient"),
                             (LoginHistory, "user")):
            self.assertTrue(any(index.fields[0] == field for index in model._meta.indexes), model.__name__)

    @skipUnless(connection.vendor == "sqlite", "SQLite query plan")
    def test_look_ups_use_the_composite_indexes(self):
        cases = {
            "comment_ticket_created_idx": TicketComment.objects.filter(ticket_id=1).order_by("created_at"),
            "tickethist_ticket_created_idx": TicketHistory.objects.filter(ticket_id=1).order_by("-created_at"),
            "notif_recipient_read_idx": Notification.objects.filter(recipient_id=1).order_by("-created_at"),
            "loginhist_user_idx": LoginHistory.objects.filter(user_id=1).order_by("-created_at"),
        }
        for index, qs in cases.items():
            sql, params = qs.query.sql_with_params()
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN QUERY PLAN " + sql, params)
                plan = " ".join(row[-1] for row in cursor.fetchall())
            self.assertIn(index, plan)
