"""The SLA check lets other people save while it catches up (audit PERF-011, Dec 2026).

On SQLite the check pauses 5 ms after every ticket for which it saved something, after that ticket's last transaction;
on both databases it reads blocks of 200 instead of 2,000 tickets. What is recorded and who is told must stay the same.
The last class starts real processes: on SQLite with a copy of the test database in a file, on PostgreSQL with the test
database itself. Invented data only.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Permission
from django.db import connection, transaction
from django.db.models import Q
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.notifications.models import Notification
from apps.sla import services as sla
from apps.sla.models import EscalationEvent, EscalationRule, SLAPolicy, TicketSLA
from apps.tickets import services as tservices
from apps.tickets.models import Category, Ticket, TicketHistory
from tests.test_phase6 import dt, make_user
from tests.test_sla_check_cost import CheckWorld

SQLITE = connection.vendor == "sqlite"


class BlockTests(CheckWorld):
    """Twelve overdue tickets (see CheckWorld) in blocks of every size."""

    def test_block_size(self):
        self.assertEqual(sla.RUN_CHECK_CHUNK, 200)

    def test_every_block_size_gives_the_same_result_and_visits_each_ticket_once(self):
        """Gaps in the ids and finished tickets on a block border included."""
        ids = list(TicketSLA.objects.order_by("pk").values_list("pk", flat=True))
        for pk in (ids[3], ids[4], ids[11]):
            tservices.change_status(ticket=TicketSLA.objects.get(pk=pk).ticket, actor=self.tm, new_status="resolved",
                                    resolution="Solved.")
        left = [pk for pk in ids if pk not in (ids[3], ids[4], ids[11])]
        real = sla.refresh
        reference = self.outcome(dt(5, 12), mock.patch.object(sla, "RUN_CHECK_CHUNK", 2000))
        self.assertEqual(reference[0]["checked"], 9)
        for size in range(1, 11):  # 9 tickets: below, exactly at and above one, two, three ... blocks
            seen = []

            def spy(row, *args, **kwargs):
                seen.append(row.pk)
                return real(row, *args, **kwargs)
            with self.subTest(size=size):
                self.assertEqual(self.outcome(dt(5, 12), mock.patch.object(sla, "RUN_CHECK_CHUNK", size),
                                              mock.patch.object(sla, "refresh", spy)), reference)
                self.assertEqual(seen, left)

    def test_real_block_size_at_its_borders(self):
        """199, 200, 201, 400 and 401 open tickets with the real block size: each one checked once."""
        first = TicketSLA.objects.select_related("ticket").order_by("pk").first()
        TicketSLA.objects.exclude(pk=first.pk).update(resolution_met_at=dt(3, 11))
        total = 1
        for wanted in (199, 200, 201, 400, 401):
            add_overdue(wanted - total, first.ticket.requester, first.ticket.category, first.policy, prefix=f"N{wanted}")
            total, seen, real = wanted, [], sla.refresh
            with mock.patch.object(sla, "refresh", lambda row, *a: (seen.append(row.pk), real(row, *a))[1]):
                result = sla.run_check(dt(5, 12))
            with self.subTest(open_tickets=wanted):
                self.assertEqual((result["checked"], result["errors"], len(seen), len(set(seen))), (wanted, 0, wanted, wanted))

    def test_ticket_solved_before_its_block_is_read_is_not_alerted(self):
        rows = list(TicketSLA.objects.select_related("ticket").order_by("pk"))
        solved, real, done = rows[8].ticket, sla.process_escalations, []

        def someone_solves_it(row, *args):
            if not done:  # while the check works on the first ticket
                done.append(1)
                tservices.change_status(ticket=Ticket.objects.get(pk=solved.pk), actor=self.tm, new_status="resolved", resolution="x")
            return real(row, *args)
        with mock.patch.object(sla, "RUN_CHECK_CHUNK", 4), mock.patch.object(sla, "process_escalations", someone_solves_it):
            result = sla.run_check(dt(5, 12))
        self.assertEqual((result["checked"], result["errors"]), (11, 0))
        self.assertFalse(EscalationEvent.objects.filter(sla__ticket=solved).exists())
        self.assertFalse(Notification.objects.filter(object_id=str(solved.pk), event_type__startswith="sla_").exists())


def add_overdue(number, requester, category, policy, prefix="L", assignee=None, start=None):
    """Open tickets whose response and resolution targets have both passed; nothing recorded about it yet."""
    start = start or dt(3, 10)
    tickets = Ticket.objects.bulk_create([
        Ticket(number=f"{prefix}-{i:04d}", title=f"Invented fault {i}", description="d", category=category, requester=requester,
               assignee=assignee, priority=policy.priority, status="open") for i in range(number)])
    TicketSLA.objects.bulk_create([
        TicketSLA(ticket=t, policy=policy, start_at=start, response_minutes=60, resolution_minutes=120,
                  response_due_at=start + timedelta(minutes=60), resolution_due_at=start + timedelta(minutes=120))
        for t in tickets])
    return tickets


class RealTransactions(TransactionTestCase):
    """Own people, policy and rules: a TransactionTestCase cannot rely on rows created by migrations.
    Per overdue ticket: 2 breaches and 3 escalations with 1 + 1 + 2 alerts."""

    def setUp(self):
        self.manager = make_user("manager", is_superuser=True)
        self.manager.user_permissions.add(Permission.objects.get(content_type__app_label="tickets", codename="assign_ticket"))
        self.helper, self.requester = make_user("helper", is_superuser=True), make_user("requester")
        self.category = Category.objects.create(name="Example category")
        SLAPolicy.objects.update(is_active=False)
        self.policy = SLAPolicy.objects.create(name="Example policy", priority="high", response_minutes=60, resolution_minutes=120)
        for metric, level, percent, assignee, managers in (("response", 1, 100, False, True), ("resolution", 1, 75, True, False),
                                                           ("resolution", 2, 100, True, True)):
            EscalationRule.objects.create(policy=self.policy, metric=metric, level=level, at_percent=percent,
                                          notify_assignee=assignee, notify_managers=managers)

    def overdue(self, number, **kwargs):
        return add_overdue(number, self.requester, self.category, self.policy, assignee=self.helper,
                           start=timezone.now() - timedelta(days=10), **kwargs)


class PauseTests(RealTransactions):
    def pauses(self, action=sla.run_check):
        """Run the check; for every pause note (length, inside a transaction?, escalations another connection could see)."""
        seen = []

        def spy(seconds):
            open_ = connection.in_atomic_block or (SQLITE and connection.connection.in_transaction)
            seen.append((seconds, open_, EscalationEvent.objects.count()))
        with mock.patch.object(sla.time, "sleep", spy):
            result = action()
        return result, seen

    def test_one_pause_after_each_saved_ticket_and_outside_every_transaction(self):
        self.overdue(5)
        result, seen = self.pauses()
        self.assertEqual(result, {"checked": 5, "new_breaches": 10, "escalations": 15, "errors": 0})
        self.assertEqual(seen, [(0.005, False, 3 * n) for n in (1, 2, 3, 4, 5)] if SQLITE else [])

    def test_no_pause_when_nothing_was_saved(self):
        self.overdue(5)
        sla.run_check()
        result, seen = self.pauses()
        self.assertEqual((result, seen), ({"checked": 5, "new_breaches": 0, "escalations": 0, "errors": 0}, []))

    def test_a_corrected_due_date_counts_as_saved(self):
        self.overdue(3)
        sla.run_check()
        row = TicketSLA.objects.order_by("pk")[1]
        due = row.resolution_due_at
        TicketSLA.objects.filter(pk=row.pk).update(resolution_due_at=due + timedelta(hours=1))
        _result, seen = self.pauses()
        self.assertEqual(len(seen), 1 if SQLITE else 0)
        self.assertEqual(TicketSLA.objects.get(pk=row.pk).resolution_due_at, due)

    def test_pause_also_when_the_ticket_fails_after_its_breach_was_saved(self):
        self.overdue(3)
        with mock.patch.object(sla, "notify", side_effect=RuntimeError("invented failure")), self.assertLogs("apps.sla", "ERROR"):
            result, seen = self.pauses()
        self.assertEqual((result["new_breaches"], result["errors"], EscalationEvent.objects.count()), (6, 3, 0))
        self.assertEqual(seen, [(0.005, False, 0)] * 3 if SQLITE else [])
        self.assertEqual(sla.run_check()["escalations"], 9)  # the next check makes up for it

    # ---- something was committed, then the same ticket fails (owner's review, 26 Dec 2026)
    def failing(self, name, fail_on, error=RuntimeError):
        """Let the call number `fail_on` (1, 2, ...) of `sla.<name>` for every ticket raise after its normal work."""
        real, calls = getattr(sla, name), Counter()

        def work(*args, **kwargs):
            result = real(*args, **kwargs)
            ticket = kwargs["target"].pk if name == "notify" else args[0].ticket_id
            calls[ticket] += 1
            if calls[ticket] in fail_on:
                raise error("invented failure")
            return result
        return mock.patch.object(sla, name, work)

    def without_breaches(self, number):
        """Overdue tickets whose breaches are recorded already: only escalations are left to save."""
        self.overdue(number)
        TicketSLA.objects.update(response_breached=True, resolution_breached=True)

    def assert_next_check_completes(self, tickets):
        """Nothing is lost or double: the next check records exactly what the failed one did not."""
        self.assertEqual(sla.run_check()["errors"], 0)
        self.assertEqual(EscalationEvent.objects.count(), 3 * tickets)
        lines = Counter(TicketHistory.objects.filter(field="sla").values_list("ticket_id", "new_value"))
        self.assertEqual(set(lines.values()), {1})
        self.assertEqual(Counter(Notification.objects.values_list("recipient__username", flat=True)),
                         {"manager": 2 * tickets, "helper": 2 * tickets})

    def test_first_escalation_saved_then_the_second_fails(self):
        self.without_breaches(3)
        with self.failing("notify", {2}), self.assertLogs("apps.sla", "ERROR"):
            result, seen = self.pauses()
        self.assertEqual(result, {"checked": 0, "new_breaches": 0, "escalations": 0, "errors": 3})
        self.assertEqual(EscalationEvent.objects.count(), 3)  # the first escalation of each ticket stays saved
        self.assertEqual(seen, [(0.005, False, n) for n in (1, 2, 3)] if SQLITE else [])
        self.assert_next_check_completes(3)

    def test_first_breach_saved_then_the_second_fails(self):
        self.overdue(3)
        with self.failing("record_breach", {2}), self.assertLogs("apps.sla", "ERROR"):
            result, seen = self.pauses()
        self.assertEqual((result["errors"], EscalationEvent.objects.count()), (3, 0))
        self.assertEqual(list(TicketSLA.objects.values_list("response_breached", "resolution_breached")), [(True, False)] * 3)
        self.assertEqual(seen, [(0.005, False, 0)] * 3 if SQLITE else [])
        self.assert_next_check_completes(3)

    def test_breaches_saved_then_the_due_date_fails(self):
        self.overdue(2)
        TicketSLA.objects.update(resolution_due_at=None)  # a corrected due date is saved after the breaches
        with mock.patch.object(TicketSLA, "save", side_effect=RuntimeError("invented failure")), self.assertLogs("apps.sla", "ERROR"):
            result, seen = self.pauses()
        self.assertEqual((result["errors"], TicketSLA.objects.filter(response_breached=True, resolution_breached=True).count()), (2, 2))
        self.assertEqual(seen, [(0.005, False, 0)] * 2 if SQLITE else [])
        self.assert_next_check_completes(2)

    @override_settings(NOTIFICATION_EMAIL_MODE="immediate")
    def test_escalation_saved_then_the_email_step_after_its_commit_fails(self):
        self.without_breaches(2)
        with mock.patch("apps.notifications.services.deliver_now", side_effect=RuntimeError("invented failure")), \
                self.assertLogs("apps.sla", "ERROR"):
            result, seen = self.pauses()
        self.assertEqual((result["errors"], EscalationEvent.objects.count()), (2, 2))
        self.assertEqual(seen, [(0.005, False, n) for n in (1, 2)] if SQLITE else [])

    def test_no_pause_when_everything_fails_before_a_commit(self):
        self.overdue(3)
        with self.failing("record_breach", {1}), self.assertLogs("apps.sla", "ERROR"):
            result, seen = self.pauses()
        self.assertEqual((result["errors"], seen), (3, []))
        self.assertFalse(TicketSLA.objects.filter(Q(response_breached=True) | Q(resolution_breached=True)).exists())
        TicketSLA.objects.update(response_breached=True, resolution_breached=True)
        with self.failing("notify", {1}), self.assertLogs("apps.sla", "ERROR"):
            result, seen = self.pauses()
        self.assertEqual((result["errors"], seen), (3, []))
        self.assertFalse(EscalationEvent.objects.exists() or Notification.objects.exists() or TicketHistory.objects.exists())

    def test_no_pause_when_another_check_recorded_everything_first(self):
        """Lost races save nothing: the breach was claimed, the escalation refused by its unique row."""
        self.overdue(2)
        real = sla.refresh

        def the_other_check_is_faster(row, *args):
            if not EscalationEvent.objects.filter(sla=row).exists():
                TicketSLA.objects.filter(pk=row.pk).update(response_breached=True, resolution_breached=True)
                for rule in row.policy.rules.all():
                    EscalationEvent.objects.create(sla=row, rule=rule, fired_at=timezone.now(), percent_used=100, notified=1)
            return real(row, *args)
        with mock.patch.object(sla, "refresh", the_other_check_is_faster):
            result, seen = self.pauses()
        self.assertEqual((result, seen), ({"checked": 2, "new_breaches": 0, "escalations": 0, "errors": 0}, []))
        self.assertFalse(Notification.objects.exists())

    def test_a_failing_ticket_does_not_mark_the_next_one(self):
        """Ticket 1 saves something and fails, ticket 2 has nothing to do: one pause, not two."""
        self.without_breaches(2)
        done = TicketSLA.objects.order_by("pk").last()
        for rule in self.policy.rules.all():
            EscalationEvent.objects.create(sla=done, rule=rule, fired_at=timezone.now(), percent_used=100, notified=1)
        with self.failing("notify", {2}), self.assertLogs("apps.sla", "ERROR"):
            result, seen = self.pauses()
        self.assertEqual((result["checked"], result["errors"], len(seen)), (1, 1, 1 if SQLITE else 0))

    def test_failure_inside_someone_elses_transaction_never_pauses(self):
        self.without_breaches(2)

        def inside():
            with transaction.atomic():
                return sla.run_check()
        with self.failing("notify", {2}), self.assertLogs("apps.sla", "ERROR"):
            result, seen = self.pauses(inside)
        self.assertEqual((result["errors"], EscalationEvent.objects.count(), seen), (2, 2, []))

    def test_never_a_pause_inside_someone_elses_transaction(self):
        self.overdue(3)

        def inside():
            with transaction.atomic():
                return sla.run_check()
        result, seen = self.pauses(inside)
        self.assertEqual((result["escalations"], seen), (9, []))


WORKER = """
import json, os, sys, time
from config import settings as s
name, command, argument = sys.argv[1:4]
s.DATABASES["default"]["NAME"] = name          # never the installation's own database
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
import django; django.setup()
from django.db import connection
assert str(connection.settings_dict["NAME"]) == name
from apps.sla import services as sla
if command == "check":
    print("ready", flush=True); sys.stdin.readline()
    print(json.dumps(sla.run_check()))
elif command == "save":
    from django.contrib.auth import get_user_model
    from apps.tickets.models import Ticket
    from apps.tickets.services import add_comment
    ticket, author = Ticket.objects.get(number="SAVE-0000"), get_user_model().objects.get(username="helper")
    print("ready", flush=True); sys.stdin.readline()
    n = 0
    while not os.path.exists(argument):
        add_comment(ticket=ticket, author=author, body=f"Invented comment {n}"); n += 1; time.sleep(.01)
    print(json.dumps(n))
elif command == "state":
    from apps.notifications.models import Notification
    from apps.audit_logs.models import AuditLog
    from apps.sla.models import EscalationEvent, TicketSLA
    from apps.tickets.models import Ticket, TicketComment, TicketHistory
    print(json.dumps({
        "events": sorted(EscalationEvent.objects.values_list("sla__ticket__number", "rule__metric", "rule__level", "notified")),
        "alerts": sorted(Notification.objects.values_list("title", "recipient__username", "event_type")),
        "history": sorted(TicketHistory.objects.filter(field="sla").values_list("ticket__number", "new_value")),
        "audit": AuditLog.objects.filter(action="sla_event").count(), "comments": TicketComment.objects.count(),
        "breached": TicketSLA.objects.filter(response_breached=True, resolution_breached=True).count(),
        "status": sorted(set(Ticket.objects.values_list("status", flat=True)))}))
elif command == "events":
    from apps.sla.models import EscalationEvent
    while EscalationEvent.objects.count() < int(argument): time.sleep(.01)
    print("reached")
"""


class SeveralProcessesTests(RealTransactions):
    """Two checks, a stopped check and other people saving, each as a process of its own like in the real installation."""
    TICKETS = 120

    def setUp(self):
        super().setUp()
        self.overdue(self.TICKETS)
        Ticket.objects.create(number="SAVE-0000", title="Someone writes here", description="d", category=self.category,
                              requester=self.requester, assignee=self.helper, priority="low", status="open")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.name = str(connection.settings_dict["NAME"])
        if SQLITE:  # the test database lives in memory: the processes work on a copy in a file
            self.name = str(self.folder / "copy.sqlite3")
            target = sqlite3.connect(self.name)
            connection.connection.backup(target)
            target.close()

    def start(self, command, argument="-"):
        env = {**os.environ, "NOTIFICATION_EMAIL_MODE": "queue", "LOG_TO_FILES": "False"}
        process = subprocess.Popen([sys.executable, "-c", WORKER, self.name, command, str(argument)], cwd=settings.BASE_DIR, env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (process.poll() is None and process.kill(), process.communicate()))
        if command in ("check", "save"):
            self.assertEqual(process.stdout.readline().strip(), "ready", command)
        return process

    def go(self, *processes):
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()

    def answer(self, process):
        out, err = process.communicate(timeout=120)
        self.assertEqual(process.returncode, 0, err)
        return json.loads(out)

    def assert_everything_recorded_once(self):
        """Exactly what one undisturbed check records."""
        state, numbers = self.answer(self.start("state")), [f"L-{i:04d}" for i in range(self.TICKETS)]
        self.assertEqual(state["events"], sorted([n, m, level, told] for n in numbers for m, level, told in
                                                 (("response", 1, 1), ("resolution", 1, 1), ("resolution", 2, 2))))
        alerts = Counter(tuple(a) for a in state["alerts"])
        self.assertEqual((len(alerts), set(alerts.values())), (4 * self.TICKETS, {1}))
        self.assertEqual(Counter(a[1] for a in state["alerts"]), {"manager": 2 * self.TICKETS, "helper": 2 * self.TICKETS})
        self.assertEqual((len(state["history"]), len({tuple(h) for h in state["history"]})), (5 * self.TICKETS, 5 * self.TICKETS))
        self.assertEqual((state["audit"], state["breached"], state["status"]), (5 * self.TICKETS, self.TICKETS, ["open"]))
        return state

    def test_two_checks_at_the_same_moment(self):
        checks = [self.start("check") for _ in range(2)]
        self.go(*checks)
        results = [self.answer(c) for c in checks]
        self.assertEqual([(r["checked"], r["errors"]) for r in results], [(self.TICKETS, 0)] * 2)
        self.assertEqual((sum(r["new_breaches"] for r in results), sum(r["escalations"] for r in results)),
                         (2 * self.TICKETS, 3 * self.TICKETS))
        self.assert_everything_recorded_once()

    def test_a_check_that_was_stopped_is_completed_by_the_next_one(self):
        first, watcher = self.start("check"), self.start("events", 20)
        self.go(first)
        watcher.communicate(timeout=60)
        first.kill()
        first.communicate()
        done = len(self.answer(self.start("state"))["events"])
        self.assertTrue(20 <= done < 3 * self.TICKETS, done)
        second = self.start("check")
        self.go(second)
        self.assertEqual(self.answer(second), {"checked": self.TICKETS, "new_breaches": mock.ANY, "errors": 0,
                                               "escalations": 3 * self.TICKETS - done})
        self.assert_everything_recorded_once()

    def test_other_people_save_while_the_check_catches_up(self):
        stop = self.folder / "stop"
        writers, check = [self.start("save", stop) for _ in range(2)], self.start("check")
        self.go(*writers, check)
        result = self.answer(check)
        stop.touch()
        saved = [self.answer(w) for w in writers]  # a refused save would end the process with an error
        self.assertEqual(result, {"checked": self.TICKETS, "new_breaches": 2 * self.TICKETS, "escalations": 3 * self.TICKETS, "errors": 0})
        self.assertGreater(min(saved), 5)
        state_comments = self.answer(self.start("state"))["comments"]
        self.assertEqual(state_comments, sum(saved))
