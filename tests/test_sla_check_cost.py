"""Cost of the SLA check and of notifications (technical audit PERF-005 and PERF-007, Dec 2026).

The SLA check used to read the fired escalations once per SLA, load the manager list and every recipient's permissions
again for every escalation, check each recipient's visibility with one query, and insert notifications one by one.
These tests prove the faster code gives exactly the same results as the previous method, and that the work no longer
grows per SLA or per recipient. Invented data only.
"""
from contextlib import ExitStack
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from apps.audit_logs.models import AuditLog
from apps.notifications import services as notes
from apps.notifications.models import Notification, NotificationPreference
from apps.sla import services as sla
from apps.sla.models import EscalationEvent, TicketSLA
from apps.tickets import services as tservices
from apps.tickets.models import Ticket, TicketHistory
from tests.test_phase6 import World, at, dt, make_user, new_ticket

User = get_user_model()


def previous_recipients(rule, ticket, cache=None):
    """`_recipients` as it was before PERF-005 (one visibility query per person), as the reference."""
    users = []
    if rule.notify_assignee and ticket.assignee_id:
        users.append(ticket.assignee)
    if rule.notify_managers:
        users.extend(notes.users_with_permission("tickets", "assign_ticket"))
    if rule.notify_vendor and ticket.vendor_id:
        users.extend(User.objects.filter(vendor_id=ticket.vendor_id, is_active=True))
    if rule.notify_user_id and rule.notify_user.is_active:
        users.append(rule.notify_user)
    return [u for u in users if tservices.visible_tickets(u).filter(pk=ticket.pk).exists()]


def no_bulk_returning(value=False):
    """Pretend the database cannot return ids from a bulk INSERT (SQLite before 3.35)."""
    return mock.patch.object(type(connection.features), "can_return_rows_from_bulk_insert",
                             new_callable=mock.PropertyMock, return_value=value)


class CheckWorld(World):
    """Twelve high-priority tickets with different requesters, assignees and vendors, all overdue by day 5."""

    def setUp(self):
        super().setUp()
        self.req2 = make_user("req2", "Requester")
        plans = [(self.req, None, None), (self.req2, self.sup, None), (self.req, self.v1, self.acme),
                 (self.req2, self.v2, self.other), (self.req, self.sup, self.acme), (self.req2, None, None)]
        for i in range(12):
            requester, assignee, vendor = plans[i % len(plans)]
            ticket = new_ticket(requester, dt(3, 10) + timedelta(minutes=i), title=f"Example fault {i}")
            if assignee is not None:
                with at(dt(3, 10, 30)):
                    tservices.assign_ticket(ticket=ticket, actor=self.tm, assignee=assignee, vendor=vendor)
        Notification.objects.all().delete()

    def snapshot(self):
        notes_ = sorted((n.recipient.username, n.event_type, n.title, n.message, n.link, n.email_status, n.object_id)
                        for n in Notification.objects.select_related("recipient"))
        events = sorted((e.sla.ticket.number, e.rule.level, e.rule.metric, e.percent_used, e.notified)
                        for e in EscalationEvent.objects.select_related("sla__ticket", "rule"))
        slas = sorted((s.ticket.number, s.response_due_at, s.resolution_due_at, s.response_breached,
                       s.resolution_breached, s.response_breached_at, s.resolution_breached_at)
                      for s in TicketSLA.objects.select_related("ticket"))
        history = sorted(TicketHistory.objects.filter(field="sla").values_list("ticket__number", "new_value"))
        audit = AuditLog.objects.filter(action="sla_event").count()
        return notes_, events, slas, history, audit

    def outcome(self, when, *patches):
        """Run the check with `patches`, take the snapshot, then undo everything (savepoint)."""
        sid = transaction.savepoint()
        try:
            with ExitStack() as stack:
                for patch in patches:
                    stack.enter_context(patch)
                result = sla.run_check(when)
            return result, self.snapshot()
        finally:
            transaction.savepoint_rollback(sid)


class SameResultsTests(CheckWorld):
    def test_catch_up_equals_previous_method_in_every_variant(self):
        when = dt(5, 12)
        reference = self.outcome(when, mock.patch.object(sla, "_recipients", side_effect=previous_recipients))
        self.assertGreater(reference[0]["escalations"], 20)
        self.assertGreater(len(reference[1][0]), 40)
        for name, patches in [
            ("new code", ()),
            ("chunks of 5", (mock.patch.object(sla, "RUN_CHECK_CHUNK", 5),)),
            ("chunks of 1", (mock.patch.object(sla, "RUN_CHECK_CHUNK", 1),)),
            ("one INSERT per notification (old SQLite)",
             (no_bulk_returning(),)),
        ]:
            with self.subTest(name):
                self.assertEqual(self.outcome(when, *patches), reference)

    def test_step_by_step_equals_previous_method(self):
        for when in (dt(3, 14), dt(3, 16), dt(4, 10), dt(4, 14), dt(5, 12)):
            with self.subTest(when=when):
                reference = self.outcome(when, mock.patch.object(sla, "_recipients", side_effect=previous_recipients))
                self.assertEqual(self.outcome(when, mock.patch.object(sla, "RUN_CHECK_CHUNK", 4)), reference)
                sla.run_check(when)  # move on to the next step

    def test_rules_fire_once_across_chunks_and_runs(self):
        with mock.patch.object(sla, "RUN_CHECK_CHUNK", 5):
            first = sla.run_check(dt(5, 12))
            again = sla.run_check(dt(5, 13))
        self.assertEqual((first["checked"], first["errors"]), (12, 0))
        self.assertEqual(again["escalations"], 0)
        self.assertEqual(EscalationEvent.objects.count(), first["escalations"])

    def test_inactive_named_user_and_other_vendor_hear_nothing(self):
        sla.run_check(dt(5, 12))
        self.assertFalse(Notification.objects.filter(recipient=self.v2, title__contains="Example fault 0").exists())
        for n in Notification.objects.select_related("recipient"):
            ticket = Ticket.objects.get(pk=n.object_id)
            self.assertTrue(tservices.visible_tickets(n.recipient).filter(pk=ticket.pk).exists(), n)


class VisibilityHelperTests(CheckWorld):
    def test_can_see_ticket_equals_visible_tickets_for_every_person_and_ticket(self):
        self.v1.groups.clear()  # a vendor user without a role still only sees the vendor's tickets
        people = list(User.objects.all())
        tickets = list(Ticket.objects.all())
        for user in people:
            visible = set(tservices.visible_tickets(user).values_list("pk", flat=True))
            for ticket in tickets:
                with self.subTest(user=user.username, ticket=ticket.number):
                    self.assertEqual(tservices.can_see_ticket(user, ticket), ticket.pk in visible)


class WorkTests(CheckWorld):
    def test_pass_without_events_needs_the_same_queries_for_more_slas(self):
        sla.run_check(dt(5, 12))
        with CaptureQueriesContext(connection) as small:
            sla.run_check(dt(5, 13))
        for i in range(15):
            new_ticket(self.req, dt(3, 11) + timedelta(minutes=i), title=f"More faults {i}")
        sla.run_check(dt(5, 12))
        with CaptureQueriesContext(connection) as large:
            sla.run_check(dt(5, 13))
        self.assertEqual(len(large), len(small))
        self.assertLessEqual(len(large), 8)

    def test_people_are_loaded_once_per_run(self):
        with CaptureQueriesContext(connection) as ctx:
            result = sla.run_check(dt(5, 12))
        sql = [q["sql"] for q in ctx.captured_queries]
        manager_lists = [q for q in sql if q.startswith("SELECT DISTINCT") and 'FROM "accounts_user"' in q]
        permission_reads = [q for q in sql if 'FROM "auth_permission" INNER JOIN' in q]
        self.assertGreater(result["escalations"], 20)
        self.assertEqual(len(manager_lists), 1)
        self.assertLessEqual(len(permission_reads), 2 * User.objects.count())  # group + direct, once per person

    def test_notification_queries_do_not_grow_with_recipients(self):
        NotificationPreference.objects.create(user=self.sup, email_sla=False)
        people = list(User.objects.all())
        with CaptureQueriesContext(connection) as ctx:
            created = notes.notify(recipients=people, event_type="sla_warning", title="Example", link="/tickets/")
        prefs = [q for q in ctx.captured_queries if "notifications_notificationpreference" in q["sql"]]
        inserts = [q for q in ctx.captured_queries if q["sql"].startswith('INSERT INTO "notifications_notification"')]
        self.assertEqual((len(prefs), len(inserts)), (1, 1))
        self.assertEqual([n.recipient_id for n in created], [u.pk for u in people])
        self.assertTrue(all(n.pk for n in created))
        self.assertEqual(Notification.objects.get(recipient=self.sup).email_status, "skipped")
        self.assertEqual(Notification.objects.get(recipient=self.tm).email_status, "pending")

    def test_immediate_mode_gets_the_new_ids_with_and_without_bulk_returning(self):
        for returning in (True, False):
            with self.subTest(returning=returning), \
                    no_bulk_returning(returning), \
                    mock.patch.object(notes, "deliver_now") as deliver, \
                    self.captureOnCommitCallbacks(execute=True):
                created = notes.notify(recipients=[self.tm, self.adm], event_type="sla_warning", title="Example")
            deliver.assert_called_once_with([n.pk for n in created])
