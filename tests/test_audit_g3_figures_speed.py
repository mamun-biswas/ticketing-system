"""Remediation phase G3 of the audit of 25 Dec 2026 (POST_PHASE_10_CHANGES section 73).

DATA-001 one meaning of "overdue" on the dashboard, in lists and on the SLA overview; LT-08 ticket search that can use the
search indexes on PostgreSQL; PERF-010 long assignee lists of the ticket list search on demand; PERF-009 bulk actions
save ticket by ticket. Invented data only.
"""
import random
import re
from datetime import datetime, timedelta
from unittest import mock, skipUnless
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection, transaction
from django.db.models import Q
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from apps.dashboard import services as dashboard_services
from apps.sla import services as sla
from apps.sla.models import TicketSLA
from apps.tickets import services as ts
from apps.tickets.access import search_condition
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Invented-Pass1!"
S = Ticket.Status


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, f"{username}@example.test", PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


def frozen(when):
    return mock.patch("django.utils.timezone.now", return_value=when)


# ====================================================================== DATA-001
class OverdueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin, cls.support = make_user("ada", "System Administrator"), make_user("sami", "Support Staff")
        cls.requester = make_user("rafi", "Requester")
        cls.cat = Category.objects.filter(parent=None).first()
        cls.now = datetime(2030, 3, 20, 11, 30, tzinfo=ZoneInfo("Asia/Dhaka"))

    def ticket(self, created, priority="medium"):
        with frozen(created):
            ticket = ts.create_ticket(actor=self.requester, requester=self.requester, title="Example", description="d",
                                      category=self.cat, priority=priority)
        return ticket, TicketSLA.objects.get(ticket=ticket)

    def test_states(self):
        """(answered, response late, resolved, solution late, paused) -> state; due dates are in the future."""
        _, record = self.ticket(self.now)
        for answered, late1, resolved, late2, paused, expected in (
                (False, False, False, False, False, "running"), (False, True, False, False, False, "breached"),
                (True, True, False, False, False, "running"),    # the changed case: answered late, solution still in time
                (True, True, False, False, True, "paused"), (True, True, False, True, False, "breached"),
                (True, False, False, True, True, "breached"), (True, False, True, False, True, "met"),
                (True, True, True, False, True, "met_late"), (True, False, True, True, True, "met_late")):
            record.responded_at = self.now if answered else None
            record.resolution_met_at = self.now if resolved else None
            record.response_breached, record.resolution_breached, record.is_paused = late1, late2, paused
            self.assertEqual(sla.quick_state(record, self.now), expected, (answered, late1, resolved, late2, paused))
            if not resolved:  # the exact evaluation of the SLA overview says the same
                exact = sla.evaluate(record, self.now).worst_open_state
                self.assertEqual(exact == "breached", expected == "breached")

    def test_dashboard_and_overview_show_the_same_number(self):
        rng, answered_late = random.Random(3), 0
        for i in range(60):
            created = self.now - timedelta(hours=rng.randint(1, 24 * (3 if i % 2 else 12)))
            ticket, record = self.ticket(created, rng.choice(Ticket.Priority.values))
            if i % 3:  # answered after 1-60 hours, often late
                when = created + timedelta(hours=rng.randint(1, 60))
                if when < self.now:
                    with frozen(when):
                        sla.mark_response(record)
            if i % 10 == 0:
                with frozen(self.now - timedelta(minutes=5)):
                    ts.change_status(ticket=ticket, actor=self.support, new_status=S.PENDING)
        for offset in (timedelta(0), timedelta(hours=5), timedelta(days=2), timedelta(days=30)):
            now = self.now + offset
            with frozen(now):
                sla.run_check(now)
                overdue = dashboard_services.sla_figures(self.admin, now)["overdue"]
                self.assertEqual(overdue, sla.overview(self.admin, now)["counts"].get("breached", 0), offset)
            answered_late += TicketSLA.objects.filter(response_breached=True, responded_at__isnull=False,
                                                      resolution_breached=False, resolution_met_at=None).count()
        self.assertGreater(answered_late, 5)  # the case that made the two figures differ is in the data

    def test_ticket_list(self):
        def badge(html, number):
            row = html[html.index(f'<span class="tv-ref">{number}</span>'):]
            cell = row[row.index('<td class="d-none d-md-table-cell text-nowrap">'):]
            return re.sub(r"<[^>]+>|\s+", " ", cell[:cell.index("</td>")])
        late_answer, record = self.ticket(self.now - timedelta(hours=1), "low")
        TicketSLA.objects.filter(pk=record.pk).update(response_breached=True, responded_at=self.now)
        finished, record = self.ticket(self.now - timedelta(hours=1), "low")
        with frozen(self.now):
            ts.change_status(ticket=finished, actor=self.support, new_status=S.RESOLVED, resolution="Done.")
        TicketSLA.objects.filter(pk=record.pk).update(resolution_breached=True)
        open_late, record = self.ticket(self.now - timedelta(hours=1), "low")
        TicketSLA.objects.filter(pk=record.pk).update(resolution_breached=True)
        with frozen(self.now):
            self.client.force_login(self.admin)
            html = self.client.get(reverse("tickets:ticket_list")).content.decode()
        self.assertIn("On track", badge(html, late_answer.number))
        self.assertIn("Met late", badge(html, finished.number))
        self.assertNotIn("Clock paused", badge(html, finished.number))
        self.assertIn("Breached", badge(html, open_late.number))

    def test_reports_still_count_the_late_first_answer(self):
        _, record = self.ticket(self.now - timedelta(days=5), "critical")
        with frozen(self.now):
            sla.mark_response(record)
            row = next(r for r in sla.compliance(self.admin, now=self.now) if r["priority"] == "critical")
        record.refresh_from_db()
        self.assertTrue(record.response_breached)
        self.assertEqual((row["responded"], row["response_ok"]), (1, 0))


# ====================================================================== LT-08
class TicketSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.vendor = Vendor.objects.create(name="Example Vendor", status="active")
        cls.manager, cls.requester = make_user("mira", "Ticket Manager"), make_user("rafi", "Requester")
        cls.vuser = make_user("vik", "Vendor User", vendor=cls.vendor)
        people = [make_user("printer_fan", "Requester", first_name="Nadia", last_name="O'Example"),
                  make_user("u100", "Requester", first_name="Meter", last_name="Reader"), cls.requester]
        titles = ["Printer broken", "METER reading 50% wrong", "গ্যাস মিটার নষ্ট", "under_score", "back\\slash", "Plain", "Çelik"]
        cat = Category.objects.filter(parent=None).first()
        for i in range(42):
            Ticket.objects.create(number=f"TKT-2030-{i:06d}", title=titles[i % 7], category=cat, requester=people[i % 3],
                                  description=("the printer", "nothing", "O'Example said 100%")[i % 5 % 3],
                                  vendor=cls.vendor if i % 4 == 0 else None)

    TERMS = ("printer", "PRINTER", "meter", "মিটার", "%", "_", "\\", "'", "o'ex", "TKT-2030-00001", "tkt-2030", "nadia", "u1", "a",
             "plain", "çelik", "no such text", "0% w", "' OR 1=1 --")

    @staticmethod
    def as_before(q):
        """The condition of the ticket list until 26 Dec 2026."""
        return (Q(number__icontains=q) | Q(title__icontains=q) | Q(description__icontains=q) | Q(requester__username__icontains=q)
                | Q(requester__first_name__icontains=q) | Q(requester__last_name__icontains=q))

    def test_same_tickets_as_before(self):
        for user in (self.manager, self.requester, self.vuser):
            self.client.force_login(user)
            for term in self.TERMS:
                visible = ts.visible_tickets(user)
                expected = set(visible.filter(self.as_before(term)).values_list("pk", flat=True))
                found = visible.filter(search_condition(user, term))
                self.assertEqual(sorted(found.values_list("pk", flat=True)), sorted(expected), (user.username, term))
                response = self.client.get(reverse("tickets:ticket_list"), {"q": term})
                self.assertEqual(response.context["paginator"].count, len(expected), (user.username, term))

    @skipUnless(connection.vendor == "sqlite", "SQLite only")
    def test_sqlite_statement_is_unchanged(self):
        for user in (self.manager, self.requester):
            self.assertEqual(str(Ticket.objects.filter(search_condition(user, "x")).query), str(Ticket.objects.filter(self.as_before("x")).query))

    @skipUnless(connection.vendor == "postgresql", "PostgreSQL only")
    def test_postgresql_can_use_the_search_indexes(self):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")  # the test table is far too small for an index otherwise
            plan = Ticket.objects.filter(search_condition(self.manager, "printer")).order_by().explain()
        for name in ("ticket_number_search_idx", "ticket_title_search_idx", "ticket_description_search_idx"):
            self.assertIn(name, plan)
        self.assertNotIn("Seq Scan", plan)


@skipUnless(connection.vendor == "postgresql", "PostgreSQL only")
class SearchIndexMigrationTests(TransactionTestCase):
    def test_clear_message_when_the_extension_is_missing(self):
        from importlib import import_module
        migration = import_module("apps.tickets.migrations.0013_postgresql_search_indexes")

        class NoExtension:
            """A cursor that behaves like a server without PostgreSQL's contrib package."""
            def __init__(self, cursor):
                self.cursor = cursor

            def execute(self, sql, *args):
                return self.cursor.execute(sql.replace("pg_trgm", "pg_trgm_missing"), *args)

            def __getattr__(self, name):
                return getattr(self.cursor, name)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.cursor.close()
        real = connection.cursor
        with mock.patch.object(connection, "cursor", lambda: NoExtension(real())), connection.schema_editor() as editor:
            with self.assertRaisesMessage(RuntimeError, "CREATE EXTENSION pg_trgm;"):
                migration.create(None, editor)


# ====================================================================== PERF-010
class LongAssigneeListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.vendor = Vendor.objects.create(name="Example Vendor", status="active")
        cls.manager, cls.support = make_user("mira", "Ticket Manager"), make_user("sami", "Support Staff")
        cls.requester, cls.auditor = make_user("rafi", "Requester"), make_user("aud", "Auditor")
        cls.staff = [make_user(f"staff{i}", "Support Staff", first_name=f"Person{i}", last_name="Sample") for i in range(6)]
        cls.vuser = make_user("vik", "Vendor User", vendor=cls.vendor, first_name="Vik")
        cls.gone = make_user("gone", "Support Staff", is_active=False)
        cat = Category.objects.filter(parent=None).first()
        for i, person in enumerate([*cls.staff[:4], cls.vuser, cls.gone]):
            Ticket.objects.create(number=f"T-{i}", title="T", description="d", category=cat, assignee=person,
                                  requester=cls.requester if i < 2 else cls.manager, vendor=person.vendor)

    def page(self, user, **params):
        self.client.force_login(user)
        return self.client.get(reverse("tickets:ticket_list"), params)

    @staticmethod
    def options(html, name_or_id):
        select = re.search(rf'<select[^>]*(?:name="{name_or_id}"|id="{name_or_id}")[^>]*>.*?</select>', html, re.S).group(0)
        return re.findall(r'<option value="([^"]*)"', select), select

    def names(self, user, **params):
        self.client.force_login(user)
        response = self.client.get(reverse("tickets:assignee_search"), params)
        return {row["text"] for row in response.json()["results"]} if response.status_code == 200 else response.status_code

    def test_short_lists_are_unchanged(self):
        html = self.page(self.manager).content.decode()
        self.assertNotIn("data-search-url", html)
        self.assertEqual(len(self.options(html, "assignee")[0]), 3 + 6)
        self.assertIn('<optgroup label="Vendor: Example Vendor">', self.options(html, "bulkAssignee")[1])

    @override_settings(REQUESTER_CHOICES_INLINE_MAX=3)
    def test_long_lists_hold_only_the_fixed_and_the_chosen_entries(self):
        html = self.page(self.manager).content.decode()
        values, select = self.options(html, "assignee")
        self.assertEqual(values, ["", "me", "none"])
        self.assertEqual(select.count("data-keep"), 2)
        self.assertIn(f'data-search-url="{reverse("tickets:assignee_search")}"', select)
        values, select = self.options(html, "bulkAssignee")
        self.assertEqual(values, ["none"])
        self.assertIn('data-search-url="/tickets/assignees/?list=bulk"', select)
        chosen = self.staff[2]
        response = self.page(self.manager, assignee=chosen.pk)
        self.assertEqual(self.options(response.content.decode(), "assignee")[0], ["", "me", "none", str(chosen.pk)])
        self.assertEqual([t.assignee for t in response.context["tickets"]], [chosen])  # filter and its chip still work
        self.assertEqual(response.context["filter_chips"][0][1], ts.assignee_label(chosen))
        self.assertFalse(self.page(self.manager, assignee=self.auditor.pk).context["filter_form"].is_valid())

    @override_settings(REQUESTER_CHOICES_INLINE_MAX=3)
    def test_each_list_on_its_own(self):
        """The requester sees two assignees: that list stays whole."""
        values, select = self.options(self.page(self.requester).content.decode(), "assignee")
        self.assertEqual((len(values), "data-search-url" in select), (3 + 2, False))

    def test_search_finds_exactly_the_people_of_the_full_lists(self):
        label = lambda people: {ts.assignee_label(p) for p in people}  # noqa: E731
        self.assertEqual(self.names(self.manager, q="person"), label(self.staff[:4]))
        self.assertEqual(self.names(self.manager, q="gone"), label([self.gone]))  # still the assignee of a ticket
        self.assertEqual(self.names(self.manager, q="person", list="bulk"), label(self.staff))
        self.assertEqual(self.names(self.manager, q="gone", list="bulk"), set())  # cannot be assigned any more
        self.assertEqual(self.names(self.manager, q="example vendor", list="bulk"), label([self.vuser]))
        self.assertEqual(self.names(self.manager, q="Person4 sample", list="bulk"), label([self.staff[4]]))

    def test_access(self):
        self.assertEqual(self.client.get(reverse("tickets:assignee_search")).status_code, 302)
        self.assertEqual(self.names(self.requester, q=""), {ts.assignee_label(p) for p in self.staff[:2]})  # own tickets only
        self.assertEqual(self.names(self.vuser, q=""), {ts.assignee_label(self.vuser)})
        for user in (self.requester, self.vuser, self.auditor, self.support):
            self.assertEqual(self.names(user, q="", list="bulk"), 403, user.username)
        self.assertEqual(self.names(make_user("norole"), q=""), 403)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.post(reverse("tickets:assignee_search")).status_code, 405)

    def test_script_keeps_the_fixed_entries(self):
        with open("static/js/searchable-select.js", encoding="utf-8") as script:
            text = script.read()
        self.assertIn('o.hasAttribute("data-keep")', text)
        self.assertIn("opt.tvFound && answered", text)  # Enter never takes "Unassigned" while a name is typed (browser-checked)


# ====================================================================== PERF-009
class BulkTransactionTests(TransactionTestCase):
    """Real transactions; roles are created by the migrations of each table, so this class makes its own superuser."""

    def setUp(self):
        self.root = make_user("root", is_superuser=True)
        self.cat = Category.objects.create(name="Example category")
        self.tickets = [Ticket.objects.create(number=f"T-{i}", title="T", description="d", category=self.cat, requester=self.root,
                                              priority="low") for i in range(4)]
        self.client.force_login(self.root)

    def post(self):
        return self.client.post(reverse("tickets:ticket_bulk"), {"ids": [t.pk for t in self.tickets], "action": "priority",
                                                                 "priority": "high"})

    def test_no_transaction_around_all_tickets(self):
        from apps.tickets import bulk
        outside, real = [], bulk.bulk_update

        def spy(**kwargs):
            outside.append(connection.in_atomic_block)
            return real(**kwargs)
        with mock.patch.object(bulk, "bulk_update", spy), mock.patch.object(ts, "bulk_update", spy, create=True):
            self.assertEqual(self.post().status_code, 302)
        self.assertEqual(outside, [False])
        self.assertEqual(set(Ticket.objects.values_list("priority", flat=True)), {"high"})

    def test_other_people_get_a_turn_between_the_tickets_on_sqlite(self):
        from apps.tickets import bulk
        with mock.patch.object(bulk.time, "sleep") as pause:
            self.post()
        self.assertEqual(pause.call_count, 3 if connection.vendor == "sqlite" else 0)

    def test_an_unexpected_error_keeps_the_tickets_already_done(self):
        from apps.tickets import bulk
        real, calls = bulk.update_ticket_details, []

        def fails_at_the_third(**kwargs):
            calls.append(1)
            result = real(**kwargs)
            if len(calls) == 3:
                raise RuntimeError("invented failure")
            return result
        self.client.raise_request_exception = False
        with mock.patch.object(bulk, "update_ticket_details", fails_at_the_third):
            self.assertEqual(self.post().status_code, 500)
        self.assertEqual(list(Ticket.objects.order_by("number").values_list("priority", flat=True)), ["high", "high", "low", "low"])
        self.assertEqual(self.post().status_code, 302)  # repeating it does the rest
        self.assertEqual(set(Ticket.objects.values_list("priority", flat=True)), {"high"})
