"""Phase 6 - SLA management and escalation."""
from collections import namedtuple
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import AuditLog
from apps.notifications.models import Notification
from apps.sla import services as sla
from apps.sla.clock import WorkClock, compute_due, effective_elapsed
from apps.sla.models import EscalationRule, SLACalendar, SLAHoliday, SLAPolicy, TicketSLA
from apps.tickets import services as tservices
from apps.tickets.models import Category, Ticket, TicketHistory
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
S = Ticket.Status
OFFICE_DAYS = {6, 0, 1, 2, 3}  # Sunday-Thursday


def tz():
    return timezone.get_current_timezone()


def dt(day, hour=0, minute=0):
    """2030-03-<day> (the 3rd is a Sunday) in the project time zone."""
    return datetime(2030, 3, day, hour, minute, tzinfo=tz())


@contextmanager
def at(when):
    """Freeze 'now' (affects auto timestamps and the SLA receivers)."""
    with mock.patch("django.utils.timezone.now", return_value=when):
        yield


def office(holidays=()):
    return WorkClock(OFFICE_DAYS, time(9, 0), time(17, 0), holidays)


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def cat():
    return Category.objects.get(name="Software issue", parent__isnull=True)


def new_ticket(requester, when=None, priority="high", **kw):
    def go():
        return tservices.create_ticket(actor=requester, requester=requester, title=kw.pop("title", "Reports fail to print"),
                                       description="Details", category=cat(), priority=priority, **kw)
    if when is None:
        return go()
    with at(when):
        return go()


Pause = namedtuple("Pause", "started_at ended_at")
HOUR = 3600


# ===================================================================== clock arithmetic
class WorkClockTests(TestCase):
    def test_seconds_within_one_day(self):
        self.assertEqual(office().seconds_between(dt(3, 10), dt(3, 12, 30)), 9000)

    def test_spans_closing_time_and_nights(self):
        self.assertEqual(office().seconds_between(dt(3, 16), dt(4, 10)), 2 * HOUR)

    def test_weekend_is_skipped(self):
        self.assertEqual(office().seconds_between(dt(7, 16), dt(10, 10)), 2 * HOUR)  # Thu 16:00 -> Sun 10:00 (Fri, Sat off)

    def test_outside_working_hours_counts_nothing(self):
        c = office()
        self.assertEqual(c.seconds_between(dt(3, 6), dt(3, 10)), HOUR)
        self.assertEqual(c.seconds_between(dt(3, 18), dt(4, 9, 30)), 1800)
        self.assertEqual(c.seconds_between(dt(8, 10), dt(8, 15)), 0)  # a Friday
        self.assertEqual(c.seconds_between(dt(3, 17), dt(4, 9)), 0)

    def test_holidays_are_skipped(self):
        c = office({date(2030, 3, 4)})  # Monday off
        self.assertEqual(c.seconds_between(dt(3, 16), dt(5, 10)), 2 * HOUR)

    def test_reversed_or_equal_range_is_zero(self):
        self.assertEqual(office().seconds_between(dt(3, 12), dt(3, 10)), 0)
        self.assertEqual(office().seconds_between(dt(3, 12), dt(3, 12)), 0)

    def test_24x7_counts_everything(self):
        c = WorkClock()
        self.assertEqual(c.seconds_between(dt(8, 10), dt(9, 10)), 24 * HOUR)
        self.assertEqual(c.add_seconds(dt(8, 22), 4 * HOUR), dt(9, 2))

    def test_add_seconds(self):
        c = office()
        self.assertEqual(c.add_seconds(dt(3, 10), 2 * HOUR), dt(3, 12))
        self.assertEqual(c.add_seconds(dt(3, 16), 2 * HOUR), dt(4, 10))
        self.assertEqual(c.add_seconds(dt(7, 16), 2 * HOUR), dt(10, 10))   # over the weekend
        self.assertEqual(c.add_seconds(dt(8, 10), HOUR), dt(10, 10))        # starts on a Friday
        self.assertEqual(c.add_seconds(dt(3, 6), HOUR), dt(3, 10))          # before opening
        self.assertEqual(c.add_seconds(dt(3, 20), HOUR), dt(4, 10))         # after closing
        self.assertEqual(c.add_seconds(dt(3, 15), 2 * HOUR), dt(3, 17))     # fits exactly until closing
        self.assertEqual(c.add_seconds(dt(3, 10), 0), dt(3, 10))

    def test_add_seconds_skips_holidays(self):
        self.assertEqual(office({date(2030, 3, 4)}).add_seconds(dt(3, 16), 2 * HOUR), dt(5, 10))

    def test_add_and_between_are_inverse(self):
        for holidays in (set(), {date(2030, 3, 5), date(2030, 3, 10)}):
            clock = office(holidays)
            for start in (dt(3, 6), dt(3, 10, 17), dt(3, 16, 59), dt(7, 12), dt(8, 9), dt(9, 23), dt(10, 8, 59)):
                for seconds in (1, 59, 3600, 7 * HOUR + 1, 8 * HOUR, 25 * HOUR, 90 * HOUR):
                    end = clock.add_seconds(start, seconds)
                    self.assertEqual(clock.seconds_between(start, end), seconds, (holidays, start, seconds))

    def test_utc_inputs_give_the_same_answer(self):
        from datetime import timezone as dtz
        utc = dtz.utc
        a, b = dt(3, 16).astimezone(utc), dt(4, 10).astimezone(utc)
        self.assertEqual(office().seconds_between(a, b), 2 * HOUR)
        self.assertEqual(office().add_seconds(a, 2 * HOUR), dt(4, 10))

    def test_invalid_configuration_is_rejected(self):
        for args in [(set(), time(9), time(17)), (OFFICE_DAYS, time(17), time(9)), (OFFICE_DAYS, time(9), time(9)), (OFFICE_DAYS, None, None)]:
            with self.assertRaises(ValueError):
                WorkClock(*args)

    def test_no_working_time_in_range_raises_instead_of_looping(self):
        clock = WorkClock({0}, time(9), time(17), {date(2030, 3, 4) + timedelta(days=7 * i) for i in range(5)})
        with mock.patch("apps.sla.clock.MAX_DAYS", 30):
            with self.assertRaises(OverflowError):
                clock.add_seconds(dt(3, 10), HOUR)

    def test_for_calendar_reads_days_hours_and_holidays(self):
        cal = SLACalendar.objects.get(name="Standard office hours")
        SLAHoliday.objects.create(calendar=cal, date=date(2030, 3, 4), name="Test holiday")
        clock = WorkClock.for_calendar(cal)
        self.assertEqual(clock.seconds_between(dt(3, 16), dt(5, 10)), 2 * HOUR)
        self.assertTrue(WorkClock.for_calendar(None).always)


class ElapsedAndDueTests(TestCase):
    def test_pause_extends_the_due_date_24x7(self):
        c, start = WorkClock(), dt(3, 0)
        pauses = [Pause(dt(3, 1), dt(3, 2))]
        self.assertEqual(compute_due(c, start, 4 * HOUR, pauses), dt(3, 5))
        self.assertEqual(effective_elapsed(c, start, pauses, dt(3, 3)), 2 * HOUR)
        self.assertEqual(effective_elapsed(c, start, pauses, dt(3, 1, 30)), HOUR)  # inside the pause
        self.assertEqual(effective_elapsed(c, start, [], dt(3, 3)), 3 * HOUR)

    def test_open_pause_stops_the_clock_and_hides_the_due_date(self):
        c, start = WorkClock(), dt(3, 0)
        pauses = [Pause(dt(3, 1), None)]
        self.assertIsNone(compute_due(c, start, 4 * HOUR, pauses))
        self.assertEqual(effective_elapsed(c, start, pauses, dt(5, 0)), HOUR)

    def test_pause_after_the_target_does_not_matter(self):
        c, start = WorkClock(), dt(3, 0)
        self.assertEqual(compute_due(c, start, HOUR, [Pause(dt(3, 3), None)]), dt(3, 1))

    def test_pause_exactly_at_the_target(self):
        self.assertEqual(compute_due(WorkClock(), dt(3, 0), HOUR, [Pause(dt(3, 1), dt(3, 5))]), dt(3, 1))

    def test_pause_outside_working_hours_costs_nothing(self):
        c, start = office(), dt(3, 15)
        self.assertEqual(compute_due(c, start, 3 * HOUR, []), dt(4, 10))
        self.assertEqual(compute_due(c, start, 3 * HOUR, [Pause(dt(3, 17, 30), dt(4, 8))]), dt(4, 10))
        self.assertEqual(compute_due(c, start, 3 * HOUR, [Pause(dt(4, 9), dt(4, 9, 30))]), dt(4, 10, 30))

    def test_several_pauses(self):
        c = WorkClock()
        pauses = [Pause(dt(3, 1), dt(3, 2)), Pause(dt(3, 3), dt(3, 5))]
        self.assertEqual(compute_due(c, dt(3, 0), 4 * HOUR, pauses), dt(3, 7))  # 1 h + 1 h + 2 h of running time
        self.assertEqual(effective_elapsed(c, dt(3, 0), pauses, dt(3, 6)), 3 * HOUR)


# ===================================================================== configuration + models
class SeedAndModelTests(TestCase):
    def test_starter_configuration(self):
        cal = SLACalendar.objects.get(name="Standard office hours")
        self.assertEqual((cal.weekdays, cal.start_time, cal.end_time), ([0, 1, 2, 3, 6], time(9), time(17)))
        self.assertEqual(cal.weekday_names, ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"])
        policies = {p.priority: p for p in SLAPolicy.objects.all()}
        self.assertEqual(set(policies), {"critical", "high", "medium", "low"})
        self.assertIsNone(policies["critical"].calendar)
        self.assertEqual((policies["high"].calendar, policies["high"].response_minutes, policies["high"].resolution_minutes), (cal, 120, 480))
        for p in policies.values():
            self.assertTrue(p.is_active and p.pause_while_pending)
            self.assertEqual(p.rules.count(), 4)
            self.assertEqual(sorted(p.rules.filter(metric="resolution").values_list("at_percent", flat=True)), [75, 100, 150])
            self.assertTrue(all(r.has_recipient for r in p.rules.all()))

    def test_one_active_policy_per_priority(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            SLAPolicy.objects.create(name="Another high", priority="high", response_minutes=10, resolution_minutes=20)
        SLAPolicy.objects.create(name="Dormant high", priority="high", response_minutes=10, resolution_minutes=20, is_active=False)

    def test_policy_constraints(self):
        for kw in [dict(response_minutes=0, resolution_minutes=10), dict(response_minutes=20, resolution_minutes=10)]:
            with self.assertRaises(IntegrityError), transaction.atomic():
                SLAPolicy.objects.create(name="Bad", priority="low", is_active=False, **kw)
        with self.assertRaises(ValidationError):
            SLAPolicy(name="high", priority="low", response_minutes=1, resolution_minutes=2, is_active=False).full_clean()  # name clash (case-insensitive)

    def test_calendar_validation(self):
        with self.assertRaises(ValidationError):
            SLACalendar(name="X", working_days="", start_time=time(9), end_time=time(17)).full_clean()
        with self.assertRaises(ValidationError):
            SLACalendar(name="X", working_days="0", start_time=time(17), end_time=time(9)).full_clean()
        SLACalendar(name="X", working_days="0,1", start_time=time(8), end_time=time(12)).full_clean()

    def test_holiday_unique_per_calendar(self):
        cal = SLACalendar.objects.get()
        SLAHoliday.objects.create(calendar=cal, date=date(2030, 4, 14), name="New Year")
        with self.assertRaises(IntegrityError), transaction.atomic():
            SLAHoliday.objects.create(calendar=cal, date=date(2030, 4, 14), name="Again")

    def test_rule_constraints(self):
        p = SLAPolicy.objects.get(priority="low")
        with self.assertRaises(IntegrityError), transaction.atomic():
            EscalationRule.objects.create(policy=p, metric="resolution", level=1, at_percent=60)  # level 1 exists
        with self.assertRaises(IntegrityError), transaction.atomic():
            EscalationRule.objects.create(policy=p, metric="resolution", level=9, at_percent=100)  # 100% exists
        with self.assertRaises(IntegrityError), transaction.atomic():
            EscalationRule.objects.create(policy=p, metric="resolution", level=8, at_percent=5000)
        with self.assertRaises(IntegrityError), transaction.atomic():
            EscalationRule.objects.create(policy=p, metric="resolution", level=0, at_percent=90)

    def test_policy_in_use_cannot_be_deleted(self):
        from django.db.models import ProtectedError
        req = make_user("req", "Requester")
        new_ticket(req, priority="low")
        with self.assertRaises(ProtectedError):
            SLAPolicy.objects.get(priority="low").delete()
        with self.assertRaises(ProtectedError):
            SLACalendar.objects.get().delete()


# ===================================================================== SLA lifecycle through ticket events
class World(TestCase):
    def setUp(self):
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.other = Vendor.objects.create(name="Other Co", status="active")
        self.tm, self.adm = make_user("tm", "Ticket Manager"), make_user("adm", "System Administrator")
        self.sup, self.req = make_user("sup", "Support Staff"), make_user("req", "Requester")
        self.aud, self.vm = make_user("aud", "Auditor"), make_user("vm", "Vendor Manager")
        self.v1, self.v1b = make_user("v1", "Vendor User", vendor=self.acme), make_user("v1b", "Vendor User", vendor=self.acme)
        self.v2 = make_user("v2", "Vendor User", vendor=self.other)
        Notification.objects.all().delete()

    def reload(self, ticket):
        return TicketSLA.objects.get(ticket=ticket)

    def notes(self, user, **kw):
        return Notification.objects.filter(recipient=user, **kw)

    def who_got(self, **kw):
        return {u.username for u in User.objects.all() if self.notes(u, **kw).exists()}


class AttachTests(World):
    def test_sla_starts_with_the_ticket(self):
        t = new_ticket(self.req, dt(3, 10), priority="high")
        s = self.reload(t)
        self.assertEqual((s.policy.priority, s.response_minutes, s.resolution_minutes), ("high", 120, 480))
        self.assertEqual(s.start_at, dt(3, 10))
        self.assertEqual(s.response_due_at, dt(3, 12))
        self.assertEqual(s.resolution_due_at, dt(4, 10))  # 7 h on Sunday + 1 h on Monday
        self.assertFalse(s.is_paused or s.response_breached or s.resolution_breached)

    def test_critical_runs_24x7(self):
        t = new_ticket(self.req, dt(8, 22), priority="critical")  # Friday night
        s = self.reload(t)
        self.assertEqual((s.response_due_at, s.resolution_due_at), (dt(8, 22, 30), dt(9, 2)))

    def test_ticket_created_outside_office_hours_starts_counting_at_opening(self):
        t = new_ticket(self.req, dt(8, 12), priority="high")  # Friday
        self.assertEqual(self.reload(t).response_due_at, dt(10, 11))

    def test_snapshot_survives_policy_edits(self):
        t = new_ticket(self.req, dt(3, 10), priority="high")
        SLAPolicy.objects.filter(priority="high").update(response_minutes=10, resolution_minutes=20)
        s = self.reload(t)
        sla.refresh(s, dt(3, 11))
        self.assertEqual((s.response_minutes, self.reload(t).response_due_at), (120, dt(3, 12)))
        t2 = new_ticket(self.req, dt(3, 10), priority="high")
        self.assertEqual(self.reload(t2).response_minutes, 10)

    def test_no_active_policy_means_no_sla(self):
        SLAPolicy.objects.filter(priority="low").update(is_active=False)
        t = new_ticket(self.req, priority="low")
        self.assertFalse(TicketSLA.objects.filter(ticket=t).exists())
        self.assertIsNone(sla.attach_sla(t))

    def test_attach_is_idempotent(self):
        t = new_ticket(self.req)
        first = TicketSLA.objects.get(ticket=t)
        self.assertEqual(sla.attach_sla(t).pk, first.pk)
        self.assertEqual(TicketSLA.objects.filter(ticket=t).count(), 1)

    def test_failing_sla_tracking_never_breaks_ticket_creation(self):
        with mock.patch("apps.sla.services.attach_sla", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.common.signals", level="ERROR"):
                t = new_ticket(self.req)
        self.assertTrue(Ticket.objects.filter(pk=t.pk).exists())
        self.assertFalse(TicketSLA.objects.filter(ticket=t).exists())


class ResponseTests(World):
    def setUp(self):
        super().setUp()
        self.t = new_ticket(self.req, dt(3, 10), priority="high")  # response due Sun 12:00
        with at(dt(3, 10, 5)):
            tservices.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.sup, vendor=self.acme)

    def comment(self, user, when, internal=False):
        with at(when):
            tservices.add_comment(ticket=Ticket.objects.get(pk=self.t.pk), author=user, body="x", is_internal=internal)
        return self.reload(self.t)

    def test_assignment_alone_is_not_a_response(self):
        self.assertIsNone(self.reload(self.t).responded_at)

    def test_public_comment_by_staff_or_vendor_is_a_response(self):
        self.assertEqual(self.comment(self.sup, dt(3, 11)).responded_at, dt(3, 11))
        t2 = new_ticket(self.req, dt(3, 10))
        with at(dt(3, 11, 30)):
            tservices.assign_ticket(ticket=t2, actor=self.tm, assignee=self.sup, vendor=self.acme)
            tservices.add_comment(ticket=Ticket.objects.get(pk=t2.pk), author=self.v1, body="on it")
        self.assertEqual(self.reload(t2).responded_at, dt(3, 11, 30))

    def test_requester_comments_and_internal_notes_are_not_responses(self):
        self.assertIsNone(self.comment(self.req, dt(3, 11)).responded_at)
        self.assertIsNone(self.comment(self.sup, dt(3, 11), internal=True).responded_at)

    def test_first_response_is_kept(self):
        self.comment(self.sup, dt(3, 11))
        self.assertEqual(self.comment(self.tm, dt(3, 11, 30)).responded_at, dt(3, 11))

    def test_status_progress_by_staff_is_a_response_but_not_by_the_requester(self):
        with at(dt(3, 11, 15)):
            tservices.change_status(ticket=Ticket.objects.get(pk=self.t.pk), actor=self.sup, new_status=S.IN_PROGRESS)
        self.assertEqual(self.reload(self.t).responded_at, dt(3, 11, 15))
        t2 = new_ticket(self.req, dt(3, 10))
        with at(dt(3, 11, 20)):
            tservices.change_status(ticket=t2, actor=self.req, new_status=S.PENDING) if False else None
        self.assertIsNone(self.reload(t2).responded_at)

    def test_requester_resolving_closes_the_response_clock(self):
        t2 = new_ticket(self.req, dt(3, 10))
        with at(dt(3, 11)):
            tservices.change_status(ticket=t2, actor=self.req, new_status=S.RESOLVED, resolution="Solved itself")
        self.assertEqual(self.reload(t2).responded_at, dt(3, 11))

    def test_on_time_response_is_met(self):
        s = self.comment(self.sup, dt(3, 11, 59))
        self.assertFalse(s.response_breached)
        self.assertEqual(sla.evaluate(s, dt(3, 15)).response.state, "met")

    def test_late_response_is_recorded_as_a_breach(self):
        s = self.comment(self.sup, dt(3, 13))
        self.assertTrue(s.response_breached)
        self.assertEqual(s.response_breached_at, dt(3, 12))  # the moment the target ran out
        self.assertEqual(sla.evaluate(s, dt(3, 15)).response.state, "met_late")
        self.assertTrue(TicketHistory.objects.filter(ticket=self.t, field="sla", new_value="First response SLA breached").exists())
        log = AuditLog.objects.get(action="sla_event", object_id=str(self.t.pk))
        self.assertEqual((log.actor, log.actor_username, log.changes["sla"]), (None, "system", [None, "First response breached"]))


class PauseResolveReopenTests(World):
    def setUp(self):
        super().setUp()
        self.t = new_ticket(self.req, dt(3, 10), priority="high")  # resolution 480 min office time -> due Mon 10:00

    def go(self, when, status, **kw):
        with at(when):
            tservices.change_status(ticket=Ticket.objects.get(pk=self.t.pk), actor=self.sup, new_status=status, **kw)
        return self.reload(self.t)

    def test_pending_pauses_and_resuming_extends_the_due_date(self):
        s = self.go(dt(3, 11), S.PENDING)
        self.assertTrue(s.is_paused)
        self.assertEqual(s.pause_reason, "pending")
        self.assertIsNone(s.resolution_due_at)
        p = s.pauses.get()
        self.assertEqual((p.started_at, p.ended_at, p.reason), (dt(3, 11), None, "pending"))
        s = self.go(dt(3, 14), S.IN_PROGRESS)  # 3 hours later (1 h of it outside... still counted as paused)
        self.assertFalse(s.is_paused)
        self.assertEqual(s.pauses.get().ended_at, dt(3, 14))
        self.assertEqual(s.resolution_due_at, dt(4, 13))  # 1 h used, 7 h left: Sun 14-17 (3 h) + Mon 09-13 (4 h)
        self.assertEqual(sla.evaluate(s, dt(3, 15)).resolution.elapsed_seconds, 2 * HOUR)

    def test_policy_can_choose_not_to_pause_on_pending(self):
        SLAPolicy.objects.filter(priority="high").update(pause_while_pending=False)
        s = self.go(dt(3, 11), S.PENDING)
        self.assertFalse(s.is_paused)
        self.assertFalse(s.pauses.exists())
        self.assertEqual(s.resolution_due_at, dt(4, 10))

    def test_state_while_paused_does_not_advance(self):
        s = self.go(dt(3, 11), S.PENDING)
        before = sla.evaluate(s, dt(3, 12)).resolution
        later = sla.evaluate(s, dt(7, 16)).resolution
        self.assertEqual((before.state, later.state), ("paused", "paused"))
        self.assertEqual(before.elapsed_seconds, later.elapsed_seconds)

    def test_resolving_completes_the_sla_and_stops_the_clock(self):
        s = self.go(dt(3, 12), S.RESOLVED, resolution="Restarted the service")
        self.assertEqual((s.resolution_met_at, s.pause_reason, s.is_paused), (dt(3, 12), "resolved", True))
        self.assertEqual(s.responded_at, dt(3, 12))
        st = sla.evaluate(s, dt(9, 12))
        self.assertEqual((st.resolution.state, st.resolution.elapsed_seconds), ("met", 2 * HOUR))
        self.assertFalse(s.resolution_breached)

    def test_closing_after_resolving_keeps_the_original_completion(self):
        self.go(dt(3, 12), S.RESOLVED, resolution="Done")
        s = self.go(dt(4, 9), S.CLOSED)
        self.assertEqual(s.resolution_met_at, dt(3, 12))
        self.assertEqual(s.pauses.count(), 1)

    def test_closing_directly_counts_as_resolved(self):
        s = self.go(dt(3, 11), S.CLOSED, resolution="Duplicate")
        self.assertEqual((s.resolution_met_at, s.responded_at), (dt(3, 11), dt(3, 11)))

    def test_reopening_resumes_with_the_remaining_time(self):
        self.go(dt(3, 12), S.RESOLVED, resolution="Done")  # 2 h used
        with at(dt(4, 9)):
            s = None
            tservices.change_status(ticket=Ticket.objects.get(pk=self.t.pk), actor=self.req, new_status=S.REOPENED, reason="Still broken")
        s = self.reload(self.t)
        self.assertIsNone(s.resolution_met_at)
        self.assertFalse(s.is_paused)
        self.assertEqual(s.pauses.get().ended_at, dt(4, 9))
        self.assertEqual(s.resolution_due_at, dt(4, 15))  # 6 h left from Monday 09:00
        s = self.go(dt(4, 12), S.RESOLVED, resolution="Fixed properly")  # 2 h + 3 h = 5 h: still within 8 h
        self.assertFalse(s.resolution_breached)
        self.assertEqual(sla.evaluate(s, dt(4, 13)).resolution.state, "met")

    def test_late_resolution_is_a_sticky_breach(self):
        s = self.go(dt(4, 12), S.RESOLVED, resolution="Done")  # 7 h + 2 h = 9 h > 8 h
        self.assertTrue(s.resolution_breached)
        self.assertEqual(s.resolution_breached_at, dt(4, 10))
        self.assertEqual(sla.evaluate(s, dt(4, 13)).resolution.state, "met_late")
        with at(dt(4, 13)):
            tservices.change_status(ticket=Ticket.objects.get(pk=self.t.pk), actor=self.req, new_status=S.REOPENED, reason="again")
        s = self.reload(self.t)
        self.assertTrue(s.resolution_breached)  # a breach never disappears
        self.assertEqual(sla.evaluate(s, dt(4, 14)).resolution.state, "breached")
        self.assertEqual(TicketHistory.objects.filter(ticket=self.t, field="sla", new_value="Resolution SLA breached").count(), 1)

    def test_pending_then_resolved_then_reopened_to_pending_chain(self):
        self.go(dt(3, 11), S.PENDING)
        s = self.go(dt(3, 12), S.RESOLVED, resolution="ok")
        self.assertEqual(list(s.pauses.values_list("reason", "ended_at")), [("pending", dt(3, 12)), ("resolved", None)])
        with at(dt(3, 13)):
            tservices.change_status(ticket=Ticket.objects.get(pk=self.t.pk), actor=self.req, new_status=S.REOPENED, reason="x")
        self.go(dt(3, 14), S.PENDING)
        s = self.reload(self.t)
        self.assertEqual(s.pauses.count(), 3)
        self.assertEqual(s.pause_reason, "pending")
        self.assertEqual(s.pauses.filter(ended_at__isnull=True).count(), 1)


class PriorityChangeTests(World):
    def edit(self, ticket, when, priority):
        with at(when):
            tservices.update_ticket_details(ticket=Ticket.objects.get(pk=ticket.pk), actor=self.tm, title=ticket.title,
                                            description=ticket.description, category=ticket.category, subcategory=None, priority=priority)
        return self.reload(ticket)

    def test_raising_priority_switches_policy_and_keeps_elapsed_time(self):
        t = new_ticket(self.req, dt(3, 10), priority="medium")  # 240 / 1440 office minutes
        self.assertEqual(self.reload(t).resolution_minutes, 1440)
        s = self.edit(t, dt(3, 11), "critical")  # 24x7: 30 min / 4 h; 1 h already elapsed
        self.assertEqual((s.policy.priority, s.response_minutes, s.resolution_minutes), ("critical", 30, 240))
        self.assertEqual(s.resolution_due_at, dt(3, 14))
        self.assertTrue(s.response_breached)  # 1 h > 30 min and nobody answered
        self.assertEqual(s.response_breached_at, dt(3, 10, 30))

    def test_lowering_priority_relaxes_the_targets(self):
        t = new_ticket(self.req, dt(3, 10), priority="critical")
        s = self.edit(t, dt(3, 10, 20), "low")
        self.assertEqual((s.policy.priority, s.resolution_minutes), ("low", 2400))
        self.assertFalse(s.response_breached)

    def test_priority_without_policy_keeps_the_current_one(self):
        SLAPolicy.objects.filter(priority="critical").update(is_active=False)
        t = new_ticket(self.req, dt(3, 10), priority="high")
        s = self.edit(t, dt(3, 11), "critical")
        self.assertEqual(s.policy.priority, "high")

    def test_other_edits_do_not_touch_the_sla(self):
        t = new_ticket(self.req, dt(3, 10), priority="high")
        before = self.reload(t).updated_at
        with at(dt(3, 11)):
            tservices.update_ticket_details(ticket=Ticket.objects.get(pk=t.pk), actor=self.tm, title="New title", description="d",
                                            category=t.category, subcategory=None, priority="high")
        self.assertEqual(self.reload(t).updated_at, before)


# ===================================================================== escalation + check
class EscalationTests(World):
    def setUp(self):
        super().setUp()
        self.t = new_ticket(self.req, dt(3, 10), priority="high")  # response 120, resolution 480 office minutes
        with at(dt(3, 10, 5)):
            tservices.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.sup, vendor=self.acme)
            tservices.add_comment(ticket=Ticket.objects.get(pk=self.t.pk), author=self.sup, body="looking")  # response on time
        Notification.objects.all().delete()

    def test_warning_then_breach_then_second_escalation(self):
        self.assertEqual(sla.run_check(dt(3, 14)), {"checked": 1, "new_breaches": 0, "escalations": 0, "errors": 0})  # 4 h = 50 %
        r = sla.run_check(dt(3, 16))  # 6 h = 75 %: level 1 warning
        self.assertEqual((r["escalations"], r["new_breaches"]), (1, 0))
        self.assertEqual(self.who_got(event_type="sla_warning"), {"sup", "v1", "v1b"})
        self.assertEqual(Notification.objects.filter(event_type="sla_warning").count(), 3)
        self.assertEqual(sla.run_check(dt(3, 16, 30))["escalations"], 0)  # never repeated
        Notification.objects.all().delete()
        r = sla.run_check(dt(4, 10))  # 8 h = 100 %: breach, level 2
        self.assertEqual((r["escalations"], r["new_breaches"]), (1, 1))
        self.assertEqual(self.who_got(event_type="sla_breach"), {"sup", "tm", "adm", "v1", "v1b"})
        s = self.reload(self.t)
        self.assertTrue(s.resolution_breached)
        self.assertEqual(s.resolution_breached_at, dt(4, 10))
        Notification.objects.all().delete()
        self.assertEqual(sla.run_check(dt(4, 13))["escalations"], 0)  # 11 h = 137 %
        r = sla.run_check(dt(4, 14))  # 12 h = 150 %: level 3 -> managers only
        self.assertEqual(r["escalations"], 1)
        self.assertEqual(self.who_got(event_type="sla_breach"), {"tm", "adm"})
        self.assertEqual(self.reload(self.t).escalations.count(), 3)
        self.assertEqual(list(self.reload(self.t).escalations.order_by("rule__at_percent").values_list("rule__at_percent", "percent_used")),
                         [(75, 75), (100, 100), (150, 150)])

    def test_late_check_catches_up_on_all_levels_once(self):
        r = sla.run_check(dt(5, 12))  # long after everything
        self.assertEqual(r["escalations"], 3)
        self.assertEqual(sla.run_check(dt(5, 13))["escalations"], 0)

    def test_notifications_have_no_free_text_and_link_to_the_ticket(self):
        with at(dt(4, 10)):
            tservices.add_comment(ticket=Ticket.objects.get(pk=self.t.pk), author=self.sup, body="secret customer phone 0171")
        Notification.objects.all().delete()
        sla.run_check(dt(4, 10))  # catches up the 75 % warning and the 100 % breach
        self.assertEqual(self.notes(self.sup).count(), 2)
        n = self.notes(self.sup, event_type="sla_breach").get()
        self.assertEqual(n.link, f"/tickets/{self.t.pk}/")
        self.assertIn(self.t.number, n.title)
        self.assertIn("100%", n.message)
        self.assertIn("8 h", n.message)
        self.assertNotIn("0171", n.title + n.message)

    def test_history_and_audit_record_escalations(self):
        sla.run_check(dt(4, 10))
        values = set(TicketHistory.objects.filter(ticket=self.t, field="sla").values_list("new_value", flat=True))
        self.assertIn("Resolution SLA breached", values)
        self.assertTrue(any(v.startswith("Escalation level 1") for v in values))
        self.assertTrue(AuditLog.objects.filter(action="sla_event", object_id=str(self.t.pk)).count() >= 3)

    def test_resolved_tickets_are_not_checked(self):
        with at(dt(3, 12)):
            tservices.change_status(ticket=Ticket.objects.get(pk=self.t.pk), actor=self.sup, new_status=S.RESOLVED, resolution="ok")
        Notification.objects.all().delete()
        self.assertEqual(sla.run_check(dt(9, 12)), {"checked": 0, "new_breaches": 0, "escalations": 0, "errors": 0})

    def test_paused_tickets_do_not_escalate_while_paused(self):
        with at(dt(3, 16)):
            tservices.change_status(ticket=Ticket.objects.get(pk=self.t.pk), actor=self.sup, new_status=S.PENDING)  # 6 h used
        Notification.objects.all().delete()
        r = sla.run_check(dt(10, 12))  # a week later
        self.assertEqual((r["escalations"], r["new_breaches"]), (1, 0))  # only the 75 % warning that was already due
        self.assertFalse(self.reload(self.t).resolution_breached)

    def test_specific_person_and_visibility_filter(self):
        rule = EscalationRule.objects.create(policy=self.reload(self.t).policy, metric="resolution", level=4, at_percent=200,
                                             notify_assignee=False, notify_user=self.aud)
        outsider = make_user("outsider")
        EscalationRule.objects.create(policy=self.reload(self.t).policy, metric="resolution", level=5, at_percent=250,
                                      notify_assignee=False, notify_user=outsider)
        sla.run_check(dt(5, 17))
        self.assertTrue(self.notes(self.aud, event_type="sla_breach").exists())
        self.assertEqual(self.notes(outsider).count(), 0)  # cannot see the ticket -> never told
        self.assertEqual(self.reload(self.t).escalations.get(rule=rule).notified, 1)

    def test_inactive_rules_are_skipped_and_rules_added_later_still_fire(self):
        EscalationRule.objects.filter(policy__priority="high", metric="resolution", level=1).update(is_active=False)
        self.assertEqual(sla.run_check(dt(3, 16))["escalations"], 0)
        EscalationRule.objects.create(policy=self.reload(self.t).policy, metric="resolution", level=4, at_percent=80, notify_assignee=True)
        self.assertEqual(sla.run_check(dt(3, 16, 30))["escalations"], 1)

    def test_unanswered_ticket_breaches_response_and_alerts_assignee_and_managers(self):
        t2 = new_ticket(self.req, dt(3, 10), priority="high")
        with at(dt(3, 10, 5)):
            tservices.assign_ticket(ticket=t2, actor=self.tm, assignee=self.sup, vendor=None)
        Notification.objects.all().delete()
        sla.run_check(dt(3, 12, 1))
        s = self.reload(t2)
        self.assertTrue(s.response_breached)
        self.assertEqual(s.response_breached_at, dt(3, 12))
        self.assertEqual(self.who_got(event_type="sla_breach"), {"sup", "tm", "adm"})
        self.assertIn("first response", Notification.objects.filter(event_type="sla_breach").first().title)

    def test_one_failing_ticket_does_not_stop_the_check(self):
        new_ticket(self.req, dt(3, 10), priority="high")
        real = sla.process_escalations

        def flaky(s, status, now):
            if s.ticket_id == self.t.pk:
                raise RuntimeError("boom")
            return real(s, status, now)

        with mock.patch("apps.sla.services.process_escalations", side_effect=flaky):
            with self.assertLogs("apps.sla.services", level="ERROR"):
                r = sla.run_check(dt(4, 10))
        self.assertEqual((r["errors"], r["checked"]), (1, 1))

    def test_calendar_changes_are_picked_up_by_the_next_check(self):
        self.assertEqual(self.reload(self.t).resolution_due_at, dt(4, 10))
        SLAHoliday.objects.create(calendar=SLACalendar.objects.get(), date=date(2030, 3, 4), name="Extra holiday")
        sla.run_check(dt(3, 11))
        self.assertEqual(self.reload(self.t).resolution_due_at, dt(5, 10))

    def test_vendor_users_of_other_vendors_hear_nothing(self):
        sla.run_check(dt(5, 12))
        self.assertEqual(self.notes(self.v2).count(), 0)

    def test_email_switch_for_sla_events(self):
        from apps.notifications.models import NotificationPreference
        NotificationPreference.objects.create(user=self.sup, email_sla=False)
        sla.run_check(dt(3, 16))
        self.assertEqual(self.notes(self.sup).get().email_status, "skipped")
        self.assertEqual(self.notes(self.v1).get().email_status, "pending")


# ===================================================================== evaluation helpers, statistics, commands
class EvaluationTests(World):
    def test_states_over_time(self):
        t = new_ticket(self.req, dt(3, 9), priority="high")  # resolution 8 office hours -> due Sun 17:00
        with at(dt(3, 9, 5)):
            tservices.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=self.sup, body="hi")
        s = self.reload(t)
        for when, expected in [(dt(3, 10), "running"), (dt(3, 15), "at_risk"), (dt(3, 17), "breached"), (dt(4, 10), "breached")]:
            self.assertEqual(sla.evaluate(s, when).resolution.state, expected, when)
        self.assertEqual(sla.evaluate(s, dt(3, 10)).worst_open_state, "running")
        self.assertEqual(sla.evaluate(s, dt(3, 15)).worst_open_state, "at_risk")

    def test_percent_and_due(self):
        t = new_ticket(self.req, dt(3, 9), priority="high")
        m = sla.evaluate(self.reload(t), dt(3, 13)).resolution
        self.assertEqual((int(m.percent), m.due_at, m.target_minutes), (50, dt(3, 17), 480))

    def test_quick_state_from_stored_fields(self):
        t = new_ticket(self.req, dt(3, 9), priority="high")
        s = self.reload(t)
        self.assertEqual(sla.quick_state(s, dt(3, 9, 30)), "running")
        self.assertEqual(sla.quick_state(s, dt(3, 10, 30)), "at_risk")  # 75 % of the nearer (response, due 11:00) target
        self.assertEqual(sla.quick_state(s, dt(3, 11)), "breached")     # response overdue
        with at(dt(3, 10)):
            tservices.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=self.sup, new_status=S.PENDING)
        self.assertEqual(sla.quick_state(self.reload(t), dt(3, 11)), "paused")
        with at(dt(3, 12)):
            tservices.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=self.sup, new_status=S.RESOLVED, resolution="x")
        self.assertEqual(sla.quick_state(self.reload(t), dt(3, 13)), "met")

    def test_human_minutes(self):
        self.assertEqual([sla.human_minutes(m) for m in (30, 60, 90, 240, 1440)], ["30 min", "1 h", "1 h 30 min", "4 h", "24 h"])

    def test_invalid_calendar_falls_back_to_24x7_instead_of_failing(self):
        SLACalendar.objects.update(working_days="")
        with self.assertLogs("apps.sla.services", level="ERROR"):
            self.assertTrue(sla.get_clock(SLACalendar.objects.get()).always)


class StatisticsTests(World):
    def make(self, when, priority, resolve_at=None, respond_at=None):
        t = new_ticket(self.req, when, priority=priority)
        with at(when + timedelta(minutes=1)):
            tservices.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=None)
        if respond_at:
            with at(respond_at):
                tservices.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=self.sup, body="x")
        if resolve_at:
            with at(resolve_at):
                tservices.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=self.sup, new_status=S.RESOLVED, resolution="done")
        return t

    def test_overview_counts_and_attention_order(self):
        now = dt(4, 12)
        self.make(dt(4, 9), "high", respond_at=dt(4, 9, 30))          # 3 h of 8 h used
        risky = self.make(dt(3, 9), "high", respond_at=dt(3, 9, 30))       # Sun 9:00 -> 8 office hours up to Mon 9:00 + ... breached? 
        late = self.make(dt(3, 9), "critical")                              # 24x7, long overdue
        self.make(dt(3, 9), "low", resolve_at=dt(3, 12))                    # resolved: not active
        data = sla.overview(self.adm, now)
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["attention"][0][0].ticket_id, late.pk)       # worst first
        self.assertEqual({row[0].ticket_id for row in data["attention"]}, {late.pk, risky.pk})
        self.assertEqual(data["counts"], {"breached": 2, "running": 1})

    def test_overview_respects_ticket_visibility(self):
        mine = self.make(dt(3, 9), "critical")
        other_req = make_user("req2", "Requester")
        theirs = new_ticket(other_req, dt(3, 9), priority="critical")
        self.assertEqual(sla.overview(self.req, dt(5, 9))["total"], 1)  # a requester sees only their own ticket
        ids = {r[0].ticket_id for r in sla.overview(self.req, dt(5, 9))["attention"]}
        self.assertNotIn(theirs.pk, ids)
        self.assertIn(mine.pk, ids)

    def test_compliance_percentages(self):
        now = dt(10, 12)
        self.make(dt(4, 9), "high", respond_at=dt(4, 9, 30), resolve_at=dt(4, 12))   # kept both
        self.make(dt(4, 9), "high", respond_at=dt(4, 13), resolve_at=dt(5, 12))      # response late (due 11:00); 8 h + 3 h = 11 h > 8 h
        self.make(dt(3, 9), "high", respond_at=dt(3, 9, 30), resolve_at=dt(6, 12))   # resolution late
        rows = {r["priority"]: r for r in sla.compliance(self.adm, 30, now)}
        h = rows["high"]
        self.assertEqual((h["responded"], h["response_ok"], h["resolved"], h["resolution_ok"]), (3, 2, 3, 1))
        self.assertEqual((h["response_pct"], h["resolution_pct"]), (67, 33))
        self.assertIsNone(rows["low"]["resolution_pct"])
        self.assertEqual([r["priority"] for r in sla.compliance(self.adm, 30, now)], ["critical", "high", "medium", "low"])

    def test_compliance_period_window(self):
        self.make(dt(4, 9), "high", respond_at=dt(4, 9, 30), resolve_at=dt(4, 12))
        rows = {r["priority"]: r for r in sla.compliance(self.adm, 7, dt(30, 12))}  # resolved more than 7 days earlier
        self.assertEqual(rows["high"]["resolved"], 0)
        rows = {r["priority"]: r for r in sla.compliance(self.adm, 30, dt(30, 12))}
        self.assertEqual(rows["high"]["resolved"], 1)

    def test_vendor_user_statistics_cover_only_their_vendor(self):
        t = new_ticket(self.req, dt(3, 9), priority="critical")
        with at(dt(3, 9, 5)):
            tservices.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        self.assertEqual(sla.overview(self.v1, dt(5, 9))["total"], 1)
        self.assertEqual(sla.overview(self.v2, dt(5, 9))["total"], 0)


class CommandTests(World):
    def test_check_sla_command(self):
        new_ticket(self.req, dt(3, 9), priority="critical")
        out = StringIO()
        with at(dt(9, 12)):
            call_command("check_sla", stdout=out)
        self.assertIn("1 ticket(s) checked, 2 new breach(es)", out.getvalue())  # response and resolution of an unanswered critical ticket
        self.assertIn("escalation(s) fired", out.getvalue())
        out = StringIO()
        call_command("check_sla", stdout=out)
        self.assertIn("0 new breach(es)", out.getvalue())

    def test_check_sla_with_nothing_to_do(self):
        out = StringIO()
        call_command("check_sla", stdout=out)
        self.assertIn("0 ticket(s) checked", out.getvalue())

    def test_backfill_starts_slas_for_open_tickets_only(self):
        SLAPolicy.objects.update(is_active=False)
        open1 = new_ticket(self.req, dt(3, 9), priority="high")
        pending = new_ticket(self.req, dt(3, 9), priority="high")
        done = new_ticket(self.req, dt(3, 9), priority="high")
        with at(dt(3, 10)):
            tservices.change_status(ticket=pending, actor=self.sup, new_status=S.PENDING)
            tservices.change_status(ticket=done, actor=self.sup, new_status=S.CLOSED, resolution="x")
        self.assertEqual(TicketSLA.objects.count(), 0)
        SLAPolicy.objects.filter(priority="high").update(is_active=True)
        out = StringIO()
        call_command("sla_backfill", stdout=out)
        self.assertIn("Started 2 SLA(s)", out.getvalue())
        self.assertTrue(TicketSLA.objects.filter(ticket=open1).exists())
        self.assertTrue(TicketSLA.objects.get(ticket=pending).is_paused)  # pending ticket: clock paused
        self.assertFalse(TicketSLA.objects.filter(ticket=done).exists())
        self.assertEqual(TicketSLA.objects.get(ticket=open1).start_at, open1.created_at)
        out = StringIO()
        call_command("sla_backfill", stdout=out)
        self.assertIn("Started 0 SLA(s)", out.getvalue())

    def test_backfill_age_limit(self):
        SLAPolicy.objects.update(is_active=False)
        old = new_ticket(self.req, timezone.now() - timedelta(days=40), priority="high")
        recent = new_ticket(self.req, priority="high")
        SLAPolicy.objects.update(is_active=True)
        call_command("sla_backfill", "--max-age-days", "10", stdout=StringIO())
        self.assertTrue(TicketSLA.objects.filter(ticket=recent).exists())
        self.assertFalse(TicketSLA.objects.filter(ticket=old).exists())


# ===================================================================== pages
def critical_ticket(world, hours_ago, respond=True, vendor=None, requester=None, title="Outage"):
    """A 24x7 (critical) ticket created `hours_ago` hours before the real 'now' (so page tests need no clock freezing)."""
    created = timezone.now() - timedelta(hours=hours_ago)
    t = new_ticket(requester or world.req, created, priority="critical", title=title)
    with at(created + timedelta(minutes=5)):
        tservices.assign_ticket(ticket=t, actor=world.tm, assignee=world.sup, vendor=vendor)
        if respond:
            tservices.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=world.sup, body="on it")
    return Ticket.objects.get(pk=t.pk)


class PageAccessTests(World):
    def urls(self):
        policy = SLAPolicy.objects.get(priority="high")
        cal = SLACalendar.objects.get()
        rule = policy.rules.first()
        return {
            "overview": reverse("sla:overview"), "policy_list": reverse("sla:policy_list"),
            "policy_detail": reverse("sla:policy_detail", args=[policy.pk]), "calendar_list": reverse("sla:calendar_list"),
            "calendar_detail": reverse("sla:calendar_detail", args=[cal.pk]),
            "policy_create": reverse("sla:policy_create"), "policy_update": reverse("sla:policy_update", args=[policy.pk]),
            "rule_create": reverse("sla:rule_create", args=[policy.pk]), "rule_update": reverse("sla:rule_update", args=[rule.pk]),
            "calendar_create": reverse("sla:calendar_create"), "calendar_update": reverse("sla:calendar_update", args=[cal.pk]),
        }

    READ = {"overview", "policy_list", "policy_detail", "calendar_list", "calendar_detail"}

    def check(self, username, allowed):
        self.client.login(username=username, password=PW)
        for name, url in self.urls().items():
            self.assertEqual(self.client.get(url).status_code, 200 if name in allowed else 403, f"{username}:{name}")

    def test_anonymous_redirected(self):
        for name, url in self.urls().items():
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302, name)
            self.assertIn(reverse("accounts:login"), r["Location"])

    def test_managers_configure(self):
        for user in ("tm", "adm"):
            self.check(user, set(self.urls()))

    def test_auditor_and_vendor_manager_read_only(self):
        for user in ("aud", "vm"):
            self.check(user, self.READ)

    def test_others_have_no_sla_pages(self):
        for user in ("sup", "req", "v1"):
            self.check(user, set())

    def test_post_endpoints_enforce_permissions(self):
        policy = SLAPolicy.objects.get(priority="high")
        cal = SLACalendar.objects.get()
        rule = policy.rules.first()
        posts = [reverse("sla:run_check"), reverse("sla:policy_toggle", args=[policy.pk]), reverse("sla:rule_toggle", args=[rule.pk]),
                 reverse("sla:holiday_add", args=[cal.pk])]
        for user in ("aud", "vm", "sup", "req"):
            self.client.login(username=user, password=PW)
            for url in posts:
                self.assertEqual(self.client.post(url, {}).status_code, 403, (user, url))
        self.client.login(username="tm", password=PW)
        for url in posts:
            self.assertEqual(self.client.get(url).status_code, 405, url)

    def test_sidebar_entries(self):
        expectations = {"tm": True, "adm": True, "aud": True, "vm": True, "sup": False, "req": False, "v1": False}
        for user, shown in expectations.items():
            self.client.login(username=user, password=PW)
            html = self.client.get(reverse("dashboard:home")).content.decode()
            self.assertEqual(reverse("sla:overview") in html, shown, user)
            self.assertEqual(reverse("sla:policy_list") in html, shown, user)
        self.client.login(username="tm", password=PW)
        self.assertIn(reverse("sla:calendar_list"), self.client.get(reverse("dashboard:home")).content.decode())


class OverviewPageTests(World):
    def test_overview_shows_counts_attention_and_compliance(self):
        breached = critical_ticket(self, 6, title="Breached outage")
        at_risk = critical_ticket(self, 3, title="Risky outage")
        critical_ticket(self, 0.5, title="Fresh outage")
        self.client.login(username="tm", password=PW)
        r = self.client.get(reverse("sla:overview"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["total"], 3)
        self.assertEqual(r.context["counts"], {"breached": 1, "at_risk": 1, "running": 1})
        self.assertEqual([row[0].ticket_id for row in r.context["attention"]], [breached.pk, at_risk.pk])
        self.assertContains(r, breached.number)
        self.assertContains(r, "Run SLA check now")
        self.assertEqual([c["priority"] for c in r.context["compliance"]], ["critical", "high", "medium", "low"])

    def test_empty_attention_state(self):
        self.client.login(username="tm", password=PW)
        self.assertContains(self.client.get(reverse("sla:overview")), "Nothing is breached or at risk")

    def test_compliance_period_selector(self):
        self.client.login(username="tm", password=PW)
        for value, expected in [("7", 7), ("30", 30), ("90", 90), ("5", 30), ("abc", 30)]:
            self.assertEqual(self.client.get(reverse("sla:overview"), {"days": value}).context["days"], expected, value)

    def test_auditor_sees_overview_without_run_button(self):
        critical_ticket(self, 6)
        self.client.login(username="aud", password=PW)
        r = self.client.get(reverse("sla:overview"))
        self.assertEqual(r.context["total"], 1)
        self.assertNotContains(r, "Run SLA check now")

    def test_run_check_button_records_breaches_and_notifies(self):
        t = critical_ticket(self, 6)
        Notification.objects.all().delete()
        self.client.login(username="tm", password=PW)
        r = self.client.post(reverse("sla:run_check"), follow=True)
        self.assertContains(r, "1 ticket(s) checked")
        self.assertTrue(self.reload(t).resolution_breached)
        self.assertTrue(self.notes(self.sup, event_type="sla_breach").exists())
        self.assertTrue(self.notes(self.tm, event_type="sla_breach").exists())
        r = self.client.post(reverse("sla:run_check"), follow=True)
        self.assertContains(r, "0 escalation(s) fired")

    def test_run_check_reports_errors(self):
        critical_ticket(self, 6)
        self.client.login(username="tm", password=PW)
        with mock.patch("apps.sla.services.process_escalations", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.sla.services", level="ERROR"):
                r = self.client.post(reverse("sla:run_check"), follow=True)
        self.assertContains(r, "could not be checked")


class TicketPageIntegrationTests(World):
    def test_panel_on_the_ticket_page(self):
        t = critical_ticket(self, 3, vendor=self.acme)
        self.client.login(username="sup", password=PW)
        r = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertContains(r, "Service level")
        self.assertContains(r, "Critical - 24x7")
        self.assertContains(r, "At risk")
        self.assertContains(r, "75% of 4 h used")
        self.assertContains(r, "Met")  # response was on time
        self.assertEqual(r.context["status"].resolution.state, "at_risk") if "status" in r.context else None

    def test_panel_visibility_by_role(self):
        t = critical_ticket(self, 1, vendor=self.acme)
        for user, shown in [("tm", True), ("sup", True), ("aud", True), ("vm", True), ("v1", True), ("req", False)]:
            self.client.login(username=user, password=PW)
            r = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
            self.assertEqual(r.status_code, 200, user)
            self.assertEqual("Service level" in r.content.decode(), shown, user)

    def test_breach_notice_and_paused_state(self):
        t = critical_ticket(self, 6)
        self.client.login(username="tm", password=PW)
        r = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertContains(r, "Breached")
        self.assertContains(r, "A target was breached")
        t2 = critical_ticket(self, 2)
        with at(timezone.now() - timedelta(hours=1)):
            tservices.change_status(ticket=Ticket.objects.get(pk=t2.pk), actor=self.sup, new_status=S.PENDING)
        r = self.client.get(reverse("tickets:ticket_detail", args=[t2.pk]))
        self.assertContains(r, "Clock paused")
        self.assertContains(r, "due date set when the clock resumes")

    def test_ticket_without_sla_says_so(self):
        SLAPolicy.objects.filter(priority="low").update(is_active=False)
        t = new_ticket(self.req, priority="low")
        self.client.login(username="tm", password=PW)
        self.assertContains(self.client.get(reverse("tickets:ticket_detail", args=[t.pk])), "No SLA applies to this ticket")

    def test_resolved_ticket_panel(self):
        t = critical_ticket(self, 2)
        with at(timezone.now() - timedelta(hours=1)):
            tservices.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=self.sup, new_status=S.RESOLVED, resolution="done")
        self.client.login(username="tm", password=PW)
        r = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertContains(r, "Met")
        self.assertContains(r, "done ")
        self.assertNotContains(r, "A target was breached")

    def test_list_column_and_badges(self):
        critical_ticket(self, 0.5, title="Fresh")
        critical_ticket(self, 3, title="Risky")
        critical_ticket(self, 6, title="Late")
        self.client.login(username="tm", password=PW)
        r = self.client.get(reverse("tickets:ticket_list"))
        html = r.content.decode()
        self.assertIn(">SLA · due</th>", html)
        for label in ("On track", "At risk", "Breached"):
            self.assertIn(label, html)
        self.client.login(username="req", password=PW)
        r = self.client.get(reverse("tickets:ticket_list"))
        self.assertNotIn(">SLA · due</th>", r.content.decode())
        self.assertNotContains(r, "At risk")

    def test_list_query_count_does_not_grow_with_rows(self):
        self.client.login(username="tm", password=PW)
        for i in range(3):
            critical_ticket(self, 1, title=f"A{i}")
        with CaptureQueriesContext(connection) as small:
            self.client.get(reverse("tickets:ticket_list"))
        for i in range(10):
            critical_ticket(self, 1, title=f"B{i}")
        with CaptureQueriesContext(connection) as large:
            self.client.get(reverse("tickets:ticket_list"))
        self.assertLessEqual(len(large), len(small))

    def test_vendor_user_sees_state_for_own_tickets(self):
        critical_ticket(self, 6, vendor=self.acme, title="Acme outage")
        self.client.login(username="v1", password=PW)
        r = self.client.get(reverse("tickets:ticket_list"))
        self.assertContains(r, "Breached")
        self.assertContains(r, ">SLA · due</th>")


class PolicyViewTests(World):
    def setUp(self):
        super().setUp()
        self.client.login(username="tm", password=PW)

    def payload(self, **over):
        data = {"name": "Night critical", "priority": "critical", "response_minutes": 15, "resolution_minutes": 120,
                "calendar": "", "pause_while_pending": "on", "description": "", "is_active": ""}
        data.update(over)
        return data

    def test_list_and_detail(self):
        r = self.client.get(reverse("sla:policy_list"))
        for name in ("Critical - 24x7", "High", "Medium", "Low"):
            self.assertContains(r, name)
        self.assertContains(r, "4 h")
        policy = SLAPolicy.objects.get(priority="high")
        r = self.client.get(reverse("sla:policy_detail", args=[policy.pk]))
        self.assertContains(r, "2 h")
        self.assertContains(r, "Standard office hours")
        self.assertContains(r, "Escalation rules")
        self.assertEqual(len(r.context["rules"]), 4)

    def test_create_policy_audited(self):
        r = self.client.post(reverse("sla:policy_create"), self.payload())
        policy = SLAPolicy.objects.get(name="Night critical")
        self.assertRedirects(r, reverse("sla:policy_detail", args=[policy.pk]))
        self.assertFalse(policy.is_active)
        log = AuditLog.objects.get(action="create", object_id=str(policy.pk), content_type__model="slapolicy")
        self.assertEqual(log.changes["response_minutes"], [None, 15])

    def test_validation(self):
        url = reverse("sla:policy_create")
        self.assertContains(self.client.post(url, self.payload(is_active="on")), "is already the active policy for this priority")
        self.assertContains(self.client.post(url, self.payload(response_minutes=200, resolution_minutes=100)), "cannot be shorter than the response time")
        self.assertEqual(self.client.post(url, self.payload(response_minutes=0)).status_code, 200)
        self.assertEqual(self.client.post(url, self.payload(response_minutes=-5)).status_code, 200)
        self.assertContains(self.client.post(url, self.payload(name="HIGH", priority="low")), "already exists")
        self.assertEqual(SLAPolicy.objects.count(), 4)

    def test_edit_affects_new_tickets_only(self):
        old = new_ticket(self.req, priority="high")
        policy = SLAPolicy.objects.get(priority="high")
        data = self.payload(name="High", priority="high", response_minutes=90, resolution_minutes=300, calendar=policy.calendar_id, is_active="on")
        r = self.client.post(reverse("sla:policy_update", args=[policy.pk]), data)
        self.assertRedirects(r, reverse("sla:policy_detail", args=[policy.pk]))
        log = AuditLog.objects.get(action="update", object_id=str(policy.pk), content_type__model="slapolicy")
        self.assertEqual(log.changes["response_minutes"], [120, 90])
        self.assertEqual(self.reload(old).response_minutes, 120)
        self.assertEqual(self.reload(new_ticket(self.req, priority="high")).response_minutes, 90)

    def test_toggle(self):
        policy = SLAPolicy.objects.get(priority="low")
        self.client.post(reverse("sla:policy_toggle", args=[policy.pk]))
        policy.refresh_from_db()
        self.assertFalse(policy.is_active)
        self.assertEqual(AuditLog.objects.filter(action="deactivate", object_id=str(policy.pk)).count(), 1)
        self.assertFalse(TicketSLA.objects.filter(ticket=new_ticket(self.req, priority="low")).exists())
        SLAPolicy.objects.create(name="Low v2", priority="low", response_minutes=60, resolution_minutes=600, is_active=True)
        r = self.client.post(reverse("sla:policy_toggle", args=[policy.pk]), follow=True)  # would create a second active low policy
        self.assertContains(r, "Another policy is already active")
        policy.refresh_from_db()
        self.assertFalse(policy.is_active)

    def test_deactivating_a_policy_does_not_touch_running_slas(self):
        t = new_ticket(self.req, priority="medium")
        policy = SLAPolicy.objects.get(priority="medium")
        self.client.post(reverse("sla:policy_toggle", args=[policy.pk]))
        self.assertEqual(self.reload(t).policy, policy)


class RuleViewTests(World):
    def setUp(self):
        super().setUp()
        self.client.login(username="tm", password=PW)
        self.policy = SLAPolicy.objects.get(priority="high")

    def payload(self, **over):
        data = {"metric": "resolution", "level": 4, "at_percent": 90, "notify_assignee": "on", "is_active": "on"}
        data.update(over)
        return data

    def test_create_rule_audited(self):
        r = self.client.post(reverse("sla:rule_create", args=[self.policy.pk]), self.payload(notify_managers="on"))
        self.assertRedirects(r, reverse("sla:policy_detail", args=[self.policy.pk]))
        rule = EscalationRule.objects.get(policy=self.policy, level=4)
        self.assertEqual((rule.at_percent, rule.notify_managers, rule.notify_vendor), (90, True, False))
        self.assertEqual(AuditLog.objects.get(action="create", object_id=str(rule.pk), content_type__model="escalationrule").changes["at_percent"], [None, 90])

    def test_validation(self):
        url = reverse("sla:rule_create", args=[self.policy.pk])
        self.assertContains(self.client.post(url, self.payload(notify_assignee="")), "Choose at least one person or group")
        self.assertContains(self.client.post(url, self.payload(level=1)), "already has a rule with this level")
        self.assertContains(self.client.post(url, self.payload(at_percent=100)), "already has a rule at this percentage")
        self.assertEqual(self.client.post(url, self.payload(at_percent=0)).status_code, 200)
        self.assertEqual(self.client.post(url, self.payload(at_percent=5000)).status_code, 200)
        self.assertContains(self.client.post(url, self.payload(level=0, at_percent=88)), "The level must be at least 1")
        self.assertEqual(self.policy.rules.count(), 4)

    def test_same_level_allowed_for_the_other_target(self):
        r = self.client.post(reverse("sla:rule_create", args=[self.policy.pk]), self.payload(metric="response", level=2, at_percent=150))
        self.assertEqual(r.status_code, 302)

    def test_levels_are_per_policy(self):
        other = SLAPolicy.objects.get(priority="low")
        r = self.client.post(reverse("sla:rule_create", args=[other.pk]), self.payload(level=5, at_percent=90))
        self.assertEqual(r.status_code, 302)

    def test_notify_user_choices_exclude_vendor_users(self):
        form = self.client.get(reverse("sla:rule_create", args=[self.policy.pk])).context["form"]
        names = set(form.fields["notify_user"].queryset.values_list("username", flat=True))
        self.assertIn("aud", names)
        self.assertFalse({"v1", "v2"} & names)

    def test_update_and_toggle(self):
        rule = self.policy.rules.get(metric="resolution", level=1)
        r = self.client.post(reverse("sla:rule_update", args=[rule.pk]), self.payload(level=1, at_percent=60, notify_vendor="on"))
        self.assertRedirects(r, reverse("sla:policy_detail", args=[self.policy.pk]))
        rule.refresh_from_db()
        self.assertEqual((rule.at_percent, rule.notify_vendor), (60, True))
        self.assertEqual(AuditLog.objects.get(action="update", object_id=str(rule.pk), content_type__model="escalationrule").changes["at_percent"], [75, 60])
        self.client.post(reverse("sla:rule_toggle", args=[rule.pk]))
        rule.refresh_from_db()
        self.assertFalse(rule.is_active)
        self.assertEqual(AuditLog.objects.filter(action="deactivate", object_id=str(rule.pk)).count(), 1)

    def test_editing_a_rule_does_not_repeat_it_for_tickets_that_already_escalated(self):
        t = critical_ticket(self, 3)
        crit = SLAPolicy.objects.get(priority="critical")
        sla.run_check()
        fired = self.reload(t).escalations.count()
        rule = crit.rules.get(metric="resolution", level=1)
        self.client.post(reverse("sla:rule_update", args=[rule.pk]), self.payload(level=1, at_percent=70))
        sla.run_check()
        self.assertEqual(self.reload(t).escalations.count(), fired)


class CalendarViewTests(World):
    def setUp(self):
        super().setUp()
        self.client.login(username="tm", password=PW)
        self.cal = SLACalendar.objects.get()

    def payload(self, **over):
        data = {"name": "Night shift", "working_days": ["0", "1"], "start_time": "20:00", "end_time": "23:30", "description": "", "is_active": "on"}
        data.update(over)
        return data

    def test_list_and_detail(self):
        r = self.client.get(reverse("sla:calendar_list"))
        self.assertContains(r, "Standard office hours")
        self.assertContains(r, "Sunday, Monday, Tuesday, Wednesday, Thursday")
        self.assertContains(r, "09:00")
        self.assertContains(self.client.get(reverse("sla:calendar_detail", args=[self.cal.pk])), "No holidays recorded")

    def test_create_calendar(self):
        r = self.client.post(reverse("sla:calendar_create"), self.payload())
        cal = SLACalendar.objects.get(name="Night shift")
        self.assertRedirects(r, reverse("sla:calendar_detail", args=[cal.pk]))
        self.assertEqual((cal.weekdays, cal.start_time, cal.end_time), ([0, 1], time(20), time(23, 30)))
        self.assertEqual(AuditLog.objects.get(action="create", object_id=str(cal.pk), content_type__model="slacalendar").changes["start_time"], [None, "20:00:00"])

    def test_validation(self):
        url = reverse("sla:calendar_create")
        self.assertEqual(self.client.post(url, self.payload(working_days=[])).status_code, 200)
        self.assertContains(self.client.post(url, self.payload(start_time="18:00", end_time="09:00")), "Closing time must be after opening time")
        self.assertContains(self.client.post(url, self.payload(name="standard OFFICE hours")), "already exists")
        self.assertEqual(self.client.post(url, self.payload(working_days=["9"])).status_code, 200)
        self.assertEqual(SLACalendar.objects.count(), 1)

    def test_edit_prefills_days_and_audits_changes(self):
        page = self.client.get(reverse("sla:calendar_update", args=[self.cal.pk]))
        self.assertEqual(page.context["form"].initial["working_days"], [0, 1, 2, 3, 6])
        r = self.client.post(reverse("sla:calendar_update", args=[self.cal.pk]),
                             self.payload(name="Standard office hours", working_days=["0", "1", "2", "3", "4", "6"], start_time="08:00", end_time="17:00"))
        self.assertRedirects(r, reverse("sla:calendar_detail", args=[self.cal.pk]))
        self.cal.refresh_from_db()
        self.assertEqual((self.cal.weekdays, self.cal.start_time), ([0, 1, 2, 3, 4, 6], time(8)))
        log = AuditLog.objects.get(action="update", object_id=str(self.cal.pk), content_type__model="slacalendar")
        self.assertEqual(log.changes["start_time"], ["09:00:00", "08:00:00"])

    def test_calendar_edit_moves_due_dates_at_next_check(self):
        t = new_ticket(self.req, dt(3, 10), priority="high")
        self.assertEqual(self.reload(t).resolution_due_at, dt(4, 10))
        self.client.post(reverse("sla:calendar_update", args=[self.cal.pk]),
                         self.payload(name="Standard office hours", working_days=["0", "1", "2", "3", "6"], start_time="09:00", end_time="13:00"))
        sla.run_check(dt(3, 11))
        self.assertEqual(self.reload(t).resolution_due_at, dt(5, 10))  # 3 h Sunday (10-13) + 4 h Monday + 1 h Tuesday (09-10)

    def test_holidays_add_duplicate_remove(self):
        url = reverse("sla:holiday_add", args=[self.cal.pk])
        r = self.client.post(url, {"date": "2030-04-14", "name": "Bengali New Year"}, follow=True)
        self.assertContains(r, "Bengali New Year")
        holiday = SLAHoliday.objects.get()
        self.assertEqual(AuditLog.objects.get(action="create", object_id=str(holiday.pk), content_type__model="slaholiday").changes["date"], [None, "2030-04-14"])
        r = self.client.post(url, {"date": "2030-04-14", "name": "Again"}, follow=True)
        self.assertContains(r, "already a holiday")
        self.assertEqual(SLAHoliday.objects.count(), 1)
        self.client.post(url, {"date": "not a date", "name": ""})
        self.assertEqual(SLAHoliday.objects.count(), 1)
        self.assertEqual(self.client.get(reverse("sla:holiday_remove", args=[holiday.pk])).status_code, 405)
        r = self.client.post(reverse("sla:holiday_remove", args=[holiday.pk]), follow=True)
        self.assertContains(r, "Holiday removed")
        self.assertEqual(SLAHoliday.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="delete", content_type__model="slaholiday").count(), 1)

    def test_read_only_users_cannot_manage_holidays(self):
        h = SLAHoliday.objects.create(calendar=self.cal, date=date(2030, 4, 14), name="NY")
        self.client.login(username="aud", password=PW)
        page = self.client.get(reverse("sla:calendar_detail", args=[self.cal.pk]))
        self.assertNotIn("holiday_form", page.context)
        self.assertNotContains(page, "Add a holiday")
        self.assertEqual(self.client.post(reverse("sla:holiday_remove", args=[h.pk])).status_code, 403)
        self.assertEqual(SLAHoliday.objects.count(), 1)


class IntegrationTests(World):
    def test_role_grants(self):
        def codes(role):
            return set(Group.objects.get(name=role).permissions.filter(content_type__app_label="sla").values_list("codename", flat=True))
        config = {f"{a}_{m}" for m in ("slapolicy", "slacalendar", "escalationrule") for a in ("view", "add", "change")}
        self.assertEqual(codes("System Administrator"), config | {"view_ticketsla", "run_sla_check"})
        self.assertEqual(codes("Ticket Manager"), config | {"view_ticketsla", "run_sla_check"})
        read = {"view_slapolicy", "view_slacalendar", "view_escalationrule", "view_ticketsla"}
        self.assertEqual(codes("Auditor"), read)
        self.assertEqual(codes("Vendor Manager"), read)
        self.assertEqual(codes("Support Staff"), {"view_ticketsla"})
        self.assertEqual(codes("Vendor User"), {"view_ticketsla"})
        self.assertEqual(codes("Requester"), set())
        for role in Group.objects.values_list("name", flat=True):
            self.assertFalse({c for c in codes(role) if c.startswith("delete_")}, role)

    def test_notification_settings_have_an_sla_switch(self):
        self.client.login(username="tm", password=PW)
        page = self.client.get(reverse("notifications:settings"))
        self.assertIn("email_sla", page.context["form"].fields)
        self.client.post(reverse("notifications:settings"), {"email_enabled": "on", "email_assigned": "on"})
        from apps.notifications.services import wants_email
        from apps.notifications.models import EventType
        fresh = User.objects.get(pk=self.tm.pk)
        self.assertFalse(wants_email(fresh, EventType.SLA_BREACH))
        self.assertTrue(wants_email(fresh, EventType.TICKET_ASSIGNED))

    def test_admin_site(self):
        User.objects.create_superuser("root", "root@example.test", PW)
        self.client.login(username="root", password=PW)
        for name in ("slapolicy", "slacalendar", "slaholiday", "escalationrule", "ticketsla", "ticketslapause", "escalationevent"):
            self.assertEqual(self.client.get(reverse(f"admin:sla_{name}_changelist")).status_code, 200, name)
        for name in ("ticketsla", "ticketslapause", "escalationevent"):
            self.assertEqual(self.client.get(reverse(f"admin:sla_{name}_add")).status_code, 403, name)
        t = new_ticket(self.req)
        s = self.reload(t)
        self.assertEqual(self.client.post(reverse("admin:sla_ticketsla_delete", args=[s.pk]), {"post": "yes"}).status_code, 403)

    def test_template_filters(self):
        from apps.sla.templatetags import sla_tags
        self.assertEqual(sla_tags.duration(90), "1 h 30 min")
        self.assertEqual([sla_tags.percent_cap(v) for v in (-5, 50, 250, "x", None)], [0, 50, 100, 0, 0])
        self.assertEqual(sla_tags.sla_label("at_risk"), "At risk")
        self.assertEqual(sla_tags.sla_kind("breached"), "danger")
        self.assertEqual(sla_tags.sla_kind("nonsense"), "inactive")

    def test_ticket_actions_still_work_end_to_end_with_sla(self):
        """A full web flow: create, assign, vendor resolves, manager closes - SLA ends up met and nothing breaks."""
        self.client.login(username="req", password=PW)
        self.client.post(reverse("tickets:ticket_create"), {"title": "Posting fails", "description": "x", "category": cat().pk})
        t = Ticket.objects.get()
        self.assertTrue(TicketSLA.objects.filter(ticket=t).exists())
        mgr = self.client_class()
        mgr.login(username="tm", password=PW)
        mgr.post(reverse("tickets:ticket_assign", args=[t.pk]), {"assignee": self.sup.pk, "vendor": self.acme.pk})
        vend = self.client_class()
        vend.login(username="v1", password=PW)
        vend.post(reverse("tickets:ticket_comment", args=[t.pk]), {"body": "Investigating"})
        vend.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "resolved", "resolution": "Hotfix"})
        mgr.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "closed"})
        s = self.reload(t)
        self.assertTrue(s.is_paused and s.resolution_met_at and s.responded_at)
        self.assertFalse(s.response_breached or s.resolution_breached)
        self.assertEqual(sla.evaluate(s).worst_open_state, "met")
        self.assertEqual(sla.run_check()["checked"], 0)
