"""Remediation phase G4 of the audit of 25 Dec 2026 and the owner's "at risk" decision of 26 Dec 2026
(POST_PHASE_10_CHANGES section 74).

"At risk" in working time on the dashboard, with the same figures as the SLA overview; CODE-007 filters survive the
automatic sign-out. (TEST-006 is corrected in test_audit_phase3.py.) Invented data only.
"""
import random
from datetime import datetime, timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.dashboard import services as dashboard
from apps.sla import services as sla
from apps.sla.models import TicketSLA
from apps.tickets import services as ts
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Invented-Pass1!"


def make_user(username, role, **kw):
    user = User.objects.create_user(username, f"{username}@example.test", PW, **kw)
    user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


def frozen(when):
    return mock.patch("django.utils.timezone.now", return_value=when)


class AtRiskTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.vendor = Vendor.objects.create(name="Example Vendor", status="active")
        cls.admin, cls.manager = make_user("ada", "System Administrator"), make_user("mira", "Ticket Manager")
        cls.requester, cls.vuser = make_user("rafi", "Requester"), make_user("vik", "Vendor User", vendor=cls.vendor)
        cls.cat = Category.objects.filter(parent=None).first()
        cls.zone = ZoneInfo("Asia/Dhaka")
        cls.now = datetime(2030, 3, 20, 11, 30, tzinfo=cls.zone)

    def ticket(self, created, priority="medium", vendor=False, title="Example"):
        with frozen(created):
            ticket = ts.create_ticket(actor=self.requester, requester=self.requester, title=title, description="d",
                                      category=self.cat, priority=priority)
            if vendor:
                ts.assign_ticket(ticket=ticket, actor=self.manager, assignee=self.vuser, vendor=self.vendor)
        return ticket

    def states(self, moment, number=80):
        rng = random.Random(8)
        for i in range(number):
            ticket = self.ticket(self.now - timedelta(minutes=rng.randint(10, 60 * 24 * 12)), rng.choice(Ticket.Priority.values),
                                 vendor=i % 4 == 0)
            if i % 2:
                with frozen(self.now):
                    sla.mark_response(TicketSLA.objects.get(ticket=ticket))
        with frozen(moment):
            sla.run_check(moment)

    def test_same_figures_on_both_pages_at_any_moment(self):
        self.states(self.now)
        seen, clock_time_differs = set(), 0
        for hours in range(0, 24 * 6, 5):  # nights, the weekend, inside and outside working hours
            now = self.now + timedelta(hours=hours)
            for user in (self.admin, self.vuser):
                with frozen(now):
                    data = dashboard.dashboard(user, now)["sla"]
                counts = sla.overview(user, now)["counts"]
                self.assertEqual((data["overdue"], data["at_risk"]), (counts.get("breached", 0), counts.get("at_risk", 0)), (user, now))
                seen.add(data["at_risk"])
            clock = sla.quick_state_counts(sla.active_slas(self.admin), now)
            clock_time_differs += clock["at_risk"] != sla.overview(self.admin, now)["counts"].get("at_risk", 0)
        self.assertGreater(len(seen), 3)
        self.assertGreater(clock_time_differs, 3)  # the data contains what made the two pages differ

    @override_settings(SLA_FIGURES_CACHE_SECONDS=60)
    def test_one_calculation_for_both_pages(self):
        """Also with the cache on: opening one page and the other later shows the same numbers."""
        self.states(self.now, 20)
        sla.clear_figures_cache()
        self.addCleanup(sla.clear_figures_cache)
        self.client.force_login(self.admin)
        with mock.patch.object(sla, "overview", wraps=sla.overview) as calculation:
            home = self.client.get(reverse("dashboard:home"))
            page = self.client.get(reverse("sla:overview"))
        self.assertEqual(calculation.call_count, 1)
        self.assertEqual((home.context["sla"]["overdue"], home.context["sla"]["at_risk"]),
                         (page.context["counts"].get("breached", 0), page.context["counts"].get("at_risk", 0)))
        self.assertEqual([row["ticket"].pk for row in home.context["attention"]],
                         [row[0].ticket_id for row in page.context["attention"]][:dashboard.ATTENTION_LIMIT])

    def test_a_night_does_not_use_up_the_time(self):
        """Clock time called this ticket "at risk" in the morning although hardly any working time had passed."""
        calendar = TicketSLA.objects.get(ticket=self.ticket(self.now, "medium")).policy.calendar
        self.assertIsNotNone(calendar)  # working hours, not 24x7
        TicketSLA.objects.all().delete()
        self.ticket(datetime(2030, 3, 20, 16, 30, tzinfo=self.zone), "medium")
        record = TicketSLA.objects.get()
        moment = record.response_due_at - timedelta(minutes=record.response_minutes // 2)
        self.assertEqual(sla.quick_state(record, moment), "at_risk")  # clock time, still used by the ticket list
        with frozen(moment):
            self.assertEqual(dashboard.dashboard(self.admin, moment)["sla"]["at_risk"], 0)

    def test_vendor_users_list_uses_working_time_too(self):
        self.states(self.now)
        for hours in (0, 15, 40, 70):
            now = self.now + timedelta(hours=hours)
            with frozen(now):
                rows = dashboard.action_items(self.vuser, ts.visible_tickets(self.vuser), now)["groups"][1]["rows"]
            exact = {s.ticket_id: sla.evaluate(s, now).worst_open_state for s in TicketSLA.objects.select_related("policy__calendar")}
            self.assertEqual([row["state"] for row in rows], [exact[row["ticket"].pk] for row in rows])

    def test_queries_do_not_grow_with_the_tickets(self):
        def count(user):
            with CaptureQueriesContext(connection) as queries:
                dashboard.dashboard(user, self.now)
            return len(queries)
        self.states(self.now, 12)
        for user in (self.admin, self.vuser):
            dashboard.dashboard(user, self.now)  # permissions are read once
        before = [count(user) for user in (self.admin, self.vuser)]
        self.states(self.now, 40)
        self.assertEqual([count(user) for user in (self.admin, self.vuser)], before)


@override_settings(SESSION_IDLE_TIMEOUT_MINUTES=30)
class ReturnAddressTests(TestCase):
    def setUp(self):
        make_user("bob", "Ticket Manager")
        self.client.login(username="bob", password=PW)

    def after_a_break(self, address, method="get"):
        self.client.get(reverse("dashboard:home"))
        session = self.client.session
        session["_tv_last_seen"] = int(timezone.now().timestamp()) - 31 * 60
        session.save()
        return getattr(self.client, method)(address)

    def test_all_filters_are_back_after_signing_in(self):
        for query in ("q=abc&status=open", "q=a%26b%3D1&status=open&priority=high&page=2", "q=%E0%A6%97%E0%A7%8D%E0%A6%AF%E0%A6%BE%E0%A6%B8&sort=-created",
                      "q=50%25+off&scope=assigned", "q=%23tag&status=pending"):
            address = f"{reverse('tickets:ticket_list')}?{query}"
            response = self.after_a_break(address)
            self.assertEqual(response.status_code, 302)
            login = urlsplit(response["Location"])
            self.assertEqual(login.path, reverse("accounts:login"))
            self.assertEqual(parse_qs(login.query), {"next": [address]})  # one value, nothing lost
            page = self.client.get(response["Location"])
            self.assertEqual(page.context["next"], address)
            back = self.client.post(reverse("accounts:login"), {"username": "bob", "password": PW, "next": page.context["next"]})
            self.assertRedirects(back, address, fetch_redirect_response=False)

    def test_other_cases_are_unchanged(self):
        login = reverse("accounts:login")
        self.assertEqual(self.after_a_break(reverse("tickets:ticket_list"))["Location"], f"{login}?next={reverse('tickets:ticket_list')}")
        self.client.login(username="bob", password=PW)
        self.assertEqual(self.after_a_break(reverse("tickets:ticket_bulk"), "post")["Location"], login)  # a save is not repeated

    def test_never_leaves_the_application(self):
        self.client.get(reverse("dashboard:home"))
        session = self.client.session
        session["_tv_last_seen"] = int(timezone.now().timestamp()) - 31 * 60
        session.save()
        response = self.client.get("/", PATH_INFO="//evil.example.test/", QUERY_STRING="a=1&b=2")
        wanted = parse_qs(urlsplit(response["Location"]).query)["next"]
        self.assertIn("evil.example.test", wanted[0])  # what was asked for; the sign-in page refuses to go there
        back = self.client.post(reverse("accounts:login"), {"username": "bob", "password": PW, "next": wanted[0]})
        self.assertRedirects(back, reverse("dashboard:home"), fetch_redirect_response=False)
