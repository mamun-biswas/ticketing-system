"""Remediation phase G5 of the audit of 25 Dec 2026 (POST_PHASE_10_CHANGES section 75).

SEC-015: a password set by an administrator must be changed before anything else can be opened; ticket list badges in
working time; requester list. DB-008: nothing new deletes data. Invented data only.
"""
import io
import random
import re
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.utils import timezone

from apps.accounts.middleware import PasswordChangeRequiredMiddleware
from apps.audit_logs.models import AuditLog, LoginHistory
from apps.dashboard import services as dashboard
from apps.sla import services as sla
from apps.sla.models import TicketSLA
from apps.tickets import services as ts
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
FIRST, OWN = "Invented-First1!", "Invented-Own-2!"
CHANGE, LOGIN = "/accounts/password/change/", "/accounts/login/"


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, f"{username}@example.test", FIRST, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


def frozen(when):
    return mock.patch("django.utils.timezone.now", return_value=when)


# ====================================================================== SEC-015
class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = make_user("root", is_superuser=True, is_staff=True)
        cls.admin, cls.person = make_user("ada", "System Administrator"), make_user("nadia", "Ticket Manager")

    def must_change(self, user):
        return User.objects.get(pk=user.pk).must_change_password

    def require(self, user=None):
        User.objects.filter(pk=(user or self.person).pk).update(must_change_password=True)

    def signed_in(self, username="nadia", password=FIRST):
        client = Client()
        response = client.post(LOGIN, {"username": username, "password": password})
        self.assertEqual(response.status_code, 302)
        return client

    def change(self, client, old=FIRST, new=OWN, again=None, query=""):
        return client.post(CHANGE + query, {"old_password": old, "new_password1": new, "new_password2": new if again is None else again})

    def as_admin(self, user=None):
        client = Client()
        client.force_login(user or self.admin)
        return client


class WhoMustChangeTests(Base):
    def new_user(self, **extra):
        return {"username": "newbie", "first_name": "New", "last_name": "Example", "email": "newbie@example.test", "is_active": "on",
                "user_type": "internal", "password1": FIRST, "password2": FIRST,
                "roles": [Group.objects.get(name="Requester").pk], **extra}

    def test_account_created_by_an_administrator(self):
        response = self.as_admin().post(reverse("accounts:user_create"), self.new_user(), follow=True)
        self.assertContains(response, "must choose a new password at the first sign-in")
        user = User.objects.get(username="newbie")
        self.assertTrue(user.must_change_password)
        client = self.signed_in("newbie")
        self.assertRedirects(client.get("/"), CHANGE)
        self.assertRedirects(self.change(client), "/")
        self.assertFalse(self.must_change(user))
        self.assertEqual(client.get("/").status_code, 200)

    def test_account_that_could_not_be_created(self):
        self.as_admin().post(reverse("accounts:user_create"), self.new_user(password2="Something-Else3!"))
        self.assertFalse(User.objects.filter(username="newbie").exists())

    def test_vendor_user_too(self):
        vendor = Vendor.objects.create(name="Example Vendor", status="active")
        self.as_admin().post(reverse("accounts:user_create"), self.new_user(
            user_type="vendor", vendor=vendor.pk, roles=[Group.objects.get(name="Vendor User").pk]))
        self.assertRedirects(self.signed_in("newbie").get(reverse("tickets:ticket_list")), f"{CHANGE}?next=/tickets/")

    def test_password_reset_by_an_administrator(self):
        before = self.signed_in()  # signed in on another computer
        self.assertEqual(before.get("/").status_code, 200)
        response = self.as_admin().post(reverse("accounts:user_password_reset", args=[self.person.pk]),
                                        {"new_password1": "Invented-Reset3!", "new_password2": "Invented-Reset3!"}, follow=True)
        self.assertContains(response, "The person must choose a new one at the next sign-in.")
        self.assertTrue(self.must_change(self.person))
        self.assertTrue(before.get("/")["Location"].startswith(LOGIN))  # old sessions end, as before
        client = self.signed_in(password="Invented-Reset3!")
        self.assertRedirects(client.get("/"), CHANGE)
        self.assertRedirects(self.change(client, old="Invented-Reset3!"), "/")
        self.assertFalse(self.must_change(self.person))

    def test_failed_reset_changes_nothing(self):
        self.as_admin().post(reverse("accounts:user_password_reset", args=[self.person.pk]), {"new_password1": "short", "new_password2": "short"})
        self.assertFalse(self.must_change(self.person))
        self.assertTrue(User.objects.get(pk=self.person.pk).check_password(FIRST))

    def test_administrators_own_password(self):
        """Nobody else knows a password that an administrator sets for himself."""
        self.as_admin(self.root).post(reverse("accounts:user_password_reset", args=[self.root.pk]), {"new_password1": OWN, "new_password2": OWN})
        self.assertFalse(self.must_change(self.root))
        self.assertTrue(User.objects.get(pk=self.root.pk).check_password(OWN))

    def test_django_admin_site(self):
        client = self.as_admin(self.root)
        response = client.post(reverse("admin:accounts_user_add"), {"username": "siteuser", "usable_password": "true", "password1": FIRST, "password2": FIRST})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(User.objects.get(username="siteuser").must_change_password)
        address = reverse("admin:auth_user_password_change", args=[self.person.pk])
        client.post(address, {"usable_password": "true", "password1": "short", "password2": "short"})
        self.assertFalse(self.must_change(self.person))
        self.assertEqual(client.post(address, {"usable_password": "true", "password1": OWN, "password2": OWN}).status_code, 302)
        self.assertTrue(self.must_change(self.person))
        client.post(reverse("admin:auth_user_password_change", args=[self.root.pk]), {"usable_password": "true", "password1": OWN, "password2": OWN})
        self.assertFalse(self.must_change(self.root))

    def test_other_people_are_not_affected(self):
        self.assertFalse(User._meta.get_field("must_change_password").default)
        for user in (self.root, self.admin, self.person):
            self.assertFalse(user.must_change_password)
        self.assertEqual(self.signed_in().get("/").status_code, 200)

    def test_nobody_can_switch_it_off_on_a_form(self):
        self.require()
        person = {"first_name": "N", "last_name": "E", "email": "nadia@example.test", "is_active": "on", "user_type": "internal",
                  "roles": [Group.objects.get(name="Ticket Manager").pk], "must_change_password": ""}
        self.assertEqual(self.as_admin(self.root).post(reverse("accounts:user_update", args=[self.person.pk]), person).status_code, 302)
        self.assertTrue(self.must_change(self.person))
        page = self.as_admin(self.root).get(reverse("admin:accounts_user_change", args=[self.person.pk]))
        self.assertNotContains(page, 'name="must_change_password"')


class NothingElseOpensTests(Base):
    def setUp(self):
        self.require()
        self.client = self.signed_in()

    @staticmethod
    def addresses():
        """Every address of the application and the Django admin site, with invented values for its parts."""
        def walk(patterns, prefix, names):
            for item in patterns:
                part = prefix + re.sub(r"^\^|\$$|\\Z$", "", str(item.pattern))
                if isinstance(item, URLResolver):
                    yield from walk(item.url_patterns, part, names + [item.namespace] * bool(item.namespace))
                elif isinstance(item, URLPattern):
                    yield ":".join(names + [item.name or "-"]), part
        for name, route in walk(get_resolver().url_patterns, "/", []):
            route = re.sub(r"<(\w+:)?\w+>", lambda m: "x" if m[1] in ("slug:", "str:", "path:") else "1", route)
            yield name, re.sub(r"\(\?P<\w+>.*\)", "accounts", route)

    def test_every_address_leads_to_the_password_page(self):
        checked = 0
        for name, address in self.addresses():
            if name in PasswordChangeRequiredMiddleware.OPEN:
                continue
            for method in ("get", "post", "head", "put", "delete"):
                response = getattr(self.client, method)(address)
                if response.status_code == 404 and response.resolver_match is None:
                    self.fail(f"test cannot build {name}: {address}")
                self.assertEqual(response.status_code, 302, (method, name, address))
                self.assertEqual(response["Location"].split("?")[0], CHANGE, (method, name, address))
                self.assertNotIn(b"nadia@example.test", response.content)
            checked += 1
        self.assertGreater(checked, 150)
        self.assertTrue(self.must_change(self.person))

    def test_a_save_is_not_carried_out(self):
        data = {"title": "T", "description": "d", "category": Category.objects.filter(parent=None).first().pk, "priority": "low"}
        self.assertRedirects(self.client.post(reverse("tickets:ticket_create"), data), CHANGE)
        self.client.post(reverse("accounts:profile"), {"first_name": "Changed", "last_name": "X", "email": "x@example.test"})
        self.assertEqual(Ticket.objects.count(), 0)
        self.assertNotEqual(User.objects.get(pk=self.person.pk).first_name, "Changed")

    def test_background_requests_and_odd_addresses(self):
        for address in ("/tickets/requesters/?q=ada", "//tickets/", "/tickets", "/accounts/password/change/../../../tickets/", "/ACCOUNTS/profile/",
                        "/tickets/;/accounts/password/change/", "/accounts/password/change"):
            response = self.client.get(address, headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}, follow=True)
            self.assertTrue(response.request["PATH_INFO"] == CHANGE or response.status_code == 404, address)
            self.assertNotIn(b"ada@example.test", response.content)

    def test_signing_in_again_does_not_help(self):
        self.assertRedirects(self.signed_in().get("/kb/"), f"{CHANGE}?next=/kb/")
        self.assertRedirects(self.client.get(LOGIN), "/", target_status_code=302)  # already signed in -> dashboard -> password page

    def test_what_stays_open(self):
        for address in (CHANGE, "/health/", "/health/ready/"):
            self.assertEqual(self.client.get(address).status_code, 200, address)
        self.assertEqual(self.client.post(reverse("accounts:logout")).status_code, 302)
        self.assertTrue(self.client.get("/")["Location"].startswith(LOGIN))

    def test_the_page_shows_no_menu(self):
        page = self.client.get(CHANGE).content.decode()
        self.assertIn("Choose your own password", page)
        self.assertIn(reverse("accounts:logout"), page)
        for hidden in ("tvSidebar", reverse("tickets:ticket_list"), reverse("accounts:profile")):
            self.assertNotIn(hidden, page)

    def test_staff_cannot_use_the_admin_sites_own_password_page(self):
        self.require(self.root)
        client = self.signed_in("root")
        for name in ("admin:index", "admin:password_change", "admin:login"):
            self.assertEqual(client.get(reverse(name))["Location"].split("?")[0], CHANGE, name)
        client.post(reverse("admin:password_change"), {"old_password": FIRST, "new_password1": FIRST, "new_password2": FIRST})
        self.assertTrue(self.must_change(self.root))

    @override_settings(SESSION_IDLE_TIMEOUT_MINUTES=30)
    def test_automatic_sign_out_still_works(self):
        self.client.get(CHANGE)
        session = self.client.session
        session["_tv_last_seen"] = int(timezone.now().timestamp()) - 31 * 60
        session.save()
        self.assertTrue(self.client.get(CHANGE)["Location"].startswith(LOGIN))
        self.assertTrue(self.must_change(self.person))


class ChangeTests(Base):
    def setUp(self):
        self.require()
        self.client = self.signed_in()

    def test_failed_changes(self):
        for case, data in (("wrong current password", {"old": "Invented-Wrong9!"}), ("not the same twice", {"again": "Invented-Other9!"}),
                           ("too short", {"new": "Ab1!"}), ("too common", {"new": "password123"}), ("only digits", {"new": "8264019357"}),
                           ("like the e-mail address", {"new": "nadia@example"}), ("empty", {"new": ""}), ("unchanged", {"new": FIRST})):
            response = self.change(self.client, **data)
            self.assertEqual(response.status_code, 200, case)
            self.assertTrue(response.context["form"].errors, case)
            self.assertContains(response, "Choose your own password")
            self.assertTrue(self.must_change(self.person), case)
            self.assertTrue(User.objects.get(pk=self.person.pk).check_password(FIRST), case)
            self.assertEqual(self.client.get("/").status_code, 302, case)
        self.assertFalse(AuditLog.objects.filter(action="password_change").exists())

    def test_successful_change(self):
        elsewhere = self.signed_in()
        old_key = self.client.session.session_key
        self.assertRedirects(self.change(self.client), "/")  # stays signed in, straight to the dashboard
        self.assertNotEqual(self.client.session.session_key, old_key)
        self.assertFalse(self.must_change(self.person))
        self.assertTrue(elsewhere.get("/")["Location"].startswith(LOGIN))  # other sessions end
        self.assertEqual(AuditLog.objects.filter(action="password_change", object_id=str(self.person.pk), actor=self.person).count(), 1)
        self.assertContains(Client().post(LOGIN, {"username": "nadia", "password": FIRST}), "Invalid username or password")
        self.assertEqual(self.signed_in(password=OWN).get("/").status_code, 200)

    def test_the_page_asked_for_opens_afterwards(self):
        wanted = "/tickets/?q=a%26b&status=open"
        place = self.client.get(wanted)["Location"]
        self.assertRedirects(self.change(self.client, query=place[len(CHANGE):]), wanted)

    def test_never_leads_out_of_the_application(self):
        for wanted in ("https://evil.example.test/", "//evil.example.test/", "javascript:alert(1)", "\\\\evil.example.test"):
            self.require()
            User.objects.get(pk=self.person.pk)
            client = self.signed_in(password=FIRST if User.objects.get(pk=self.person.pk).check_password(FIRST) else OWN)
            old, new = (FIRST, OWN) if User.objects.get(pk=self.person.pk).check_password(FIRST) else (OWN, FIRST)
            self.assertRedirects(client.post(f"{CHANGE}?next={wanted}", {"old_password": old, "new_password1": new, "new_password2": new}), "/")

    def test_administrators_never_see_the_new_password(self):
        self.change(self.client)
        client = self.as_admin(self.root)
        pages = [reverse("accounts:user_detail", args=[self.person.pk]), reverse("accounts:user_update", args=[self.person.pk]),
                 reverse("accounts:user_password_reset", args=[self.person.pk]), reverse("admin:accounts_user_change", args=[self.person.pk]),
                 reverse("audit_logs:log_list"), reverse("audit_logs:login_list")]
        for page in pages:
            response = client.get(page)
            self.assertEqual(response.status_code, 200, page)
            self.assertNotIn(OWN, response.content.decode(), page)
        self.assertNotIn(OWN, str(list(AuditLog.objects.values())) + str(list(LoginHistory.objects.values())))
        self.assertNotIn(OWN, User.objects.get(pk=self.person.pk).password)

    def test_voluntary_change_is_as_before(self):
        User.objects.filter(pk=self.person.pk).update(must_change_password=False)
        page = self.client.get(CHANGE)
        self.assertContains(page, "You stay signed in on this device")
        self.assertRedirects(self.change(self.client, query="?next=/tickets/"), reverse("accounts:profile"))
        self.assertRedirects(self.change(self.client, old=OWN, new=OWN), reverse("accounts:profile"))  # no new rule here

    def test_a_second_reset_asks_again(self):
        self.change(self.client)
        self.as_admin().post(reverse("accounts:user_password_reset", args=[self.person.pk]), {"new_password1": FIRST, "new_password2": FIRST})
        self.assertRedirects(self.signed_in().get("/"), CHANGE)


class MigrationTests(TransactionTestCase):
    BEFORE, AFTER = [("accounts", "0009_role_audience_data")], [("accounts", "0010_user_must_change_password")]

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return MigrationExecutor(connection).loader.project_state(target).apps

    def test_existing_people_are_not_forced(self):
        self.addCleanup(self.migrate, self.AFTER)
        old = self.migrate(self.BEFORE).get_model("accounts", "User")
        for i in range(5):
            old.objects.create(username=f"existing{i}", password="x", email=f"existing{i}@example.test", is_superuser=i == 0)
        self.migrate(self.AFTER)
        self.assertEqual(User.objects.filter(must_change_password=False).count(), 5)
        self.assertEqual(User.objects.filter(must_change_password=True).count(), 0)

    def test_previous_release_can_still_add_people(self):
        """After a rollback of the program the new column is still there and must not get in the way."""
        state = MigrationExecutor(connection).loader.project_state(self.BEFORE).apps  # the previous release's idea of the table
        state.get_model("accounts", "User").objects.create(username="rolledback", password="x", email="r@example.test")
        self.assertFalse(User.objects.get(username="rolledback").must_change_password)


# ====================================================================== ticket list badges
class ListBadgeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager, cls.requester = make_user("mira", "Ticket Manager"), make_user("rafi", "Requester")
        cls.cat = Category.objects.filter(parent=None).first()
        cls.now = datetime(2030, 3, 20, 11, 30, tzinfo=ZoneInfo("Asia/Dhaka"))

    def ticket(self, created, priority="medium"):
        with frozen(created):
            return ts.create_ticket(actor=self.requester, requester=self.requester, title="Example", description="d", category=self.cat,
                                    priority=priority)

    def world(self, number=50):
        rng = random.Random(4)
        made = []
        for i in range(number):
            created = self.now - timedelta(minutes=rng.randint(10, 60 * 24 * (3 if i % 3 else 10)))
            ticket = self.ticket(created, rng.choice(Ticket.Priority.values))
            record = TicketSLA.objects.get(ticket=ticket)
            with frozen(created + (self.now - created) / 2):
                if i % 2:
                    sla.mark_response(record)
                if i % 5 == 0:
                    ts.change_status(ticket=ticket, actor=self.manager, new_status="pending")
                elif i % 7 == 0:
                    ts.change_status(ticket=ticket, actor=self.manager, new_status="resolved", resolution="Done.")
            made.append(ticket)
        return made

    def badges(self, now):
        """{number: state} as shown in the SLA column of the ticket list."""
        with frozen(now):
            self.client.force_login(self.manager)
            page = self.client.get(reverse("tickets:ticket_list"), {"per_page": 100}).content.decode()
        labels = {v: k for k, v in sla.STATE_LABELS.items()}
        found = {}
        for row in page.split("<tr>"):
            if '<span class="tv-ref">' not in row:
                continue
            number = re.search(r'<span class="tv-ref">([^<]+)</span>', row).group(1)
            cell = row[row.index('<td class="d-none d-md-table-cell text-nowrap">'):]
            text = re.sub(r"<[^>]+>", "\n", cell[:cell.index("</td>")])
            found[number] = next(labels[line.strip()] for line in text.split("\n") if line.strip() in labels)
        return found

    def test_same_state_as_the_ticket_page_and_the_dashboard(self):
        tickets, clock_time_differs, states = self.world(), 0, set()
        for hours in range(0, 60, 4):  # nights and the weekend included
            now = self.now + timedelta(hours=hours)
            shown = self.badges(now)
            self.assertEqual(len(shown), len(tickets))
            for ticket in tickets:
                record = TicketSLA.objects.select_related("policy__calendar").get(ticket=ticket)
                exact = sla.evaluate(record, now)
                expected = exact.worst_open_state if record.resolution_met_at is None else (
                    "met_late" if any(m.state == "met_late" for m in exact.metrics) else "met")
                self.assertEqual(shown[ticket.number], expected, (ticket.number, hours))
                clock_time_differs += sla.quick_state(record, now) != expected
                states.add(expected)
            with frozen(now):
                figures = dashboard.sla_figures(self.manager, now)
            self.assertEqual((list(shown.values()).count("breached"), list(shown.values()).count("at_risk")),
                             (figures["overdue"], figures["at_risk"]), hours)
        self.assertGreater(clock_time_differs, 5)  # what the list showed before is in the data
        self.assertEqual(states, {"running", "at_risk", "breached", "paused", "met"} | (states & {"met_late"}))

    def test_a_night_is_not_working_time(self):
        ticket = self.ticket(datetime(2030, 3, 20, 16, 30, tzinfo=ZoneInfo("Asia/Dhaka")))
        record = TicketSLA.objects.get(ticket=ticket)
        moment = record.response_due_at - timedelta(minutes=record.response_minutes // 2)
        self.assertEqual(sla.quick_state(record, moment), "at_risk")  # shown before
        self.assertEqual(self.badges(moment), {ticket.number: "running"})

    def test_due_dates_are_unchanged(self):
        self.world(12)
        with frozen(self.now):
            self.client.force_login(self.manager)
            page = self.client.get(reverse("tickets:ticket_list")).content.decode()
        for record in TicketSLA.objects.filter(resolution_met_at=None, is_paused=False):
            due = min(d for d in (record.response_due_at if record.responded_at is None else None, record.resolution_due_at) if d)
            self.assertIn(timezone.localtime(due).strftime("%d %b, %H:%M"), page)

    def test_queries_do_not_grow(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.badges(self.now)
            return len(queries)
        self.world(10)
        count()
        before = count()
        self.world(40)
        self.assertEqual(count(), before)

    def test_requesters_still_see_no_service_levels(self):
        self.world(3)
        self.client.force_login(self.requester)
        page = self.client.get(reverse("tickets:ticket_list")).content.decode()
        for label in ("On track", "At risk", "Breached"):
            self.assertNotIn(label, page)


# ====================================================================== requester list
class RequesterListTests(TestCase):
    """What the browser does with it was checked in Chromium (keyboard and mouse); here its two parts."""

    @override_settings(REQUESTER_CHOICES_INLINE_MAX=2)
    def test_page_and_search_are_unchanged(self):
        manager = make_user("mira", "Ticket Manager")
        for i in range(4):
            make_user(f"person{i}", "Requester")
        self.client.force_login(manager)
        page = self.client.get(reverse("tickets:ticket_create")).content.decode()
        select = re.search(r'<select[^>]*name="requester".*?</select>', page, re.S).group(0)
        self.assertEqual(re.findall(r'<option value="([^"]*)"', select), [""])  # "Myself"
        self.assertIn("data-search-url", select)
        results = self.client.get(reverse("tickets:requester_search"), {"q": "person2"}).json()["results"]
        self.assertEqual([r["text"] for r in results], ["person2 (person2)"])

    def test_script_offers_only_matching_entries_while_typing(self):
        with open("static/js/searchable-select.js", encoding="utf-8") as script:
            text = script.read()
        self.assertIn("var asked = searchUrl && typed", text)
        self.assertIn("asked && !(opt.tvFound && answered)", text)


# ====================================================================== DB-008
class NothingIsDeletedTests(TestCase):
    def test_no_new_job_or_command_deletes_records(self):
        """Owner decision of 26 Dec 2026: no automatic deletion of unread notifications, audit log or sign-in history."""
        from django.core.management import call_command, get_commands
        from apps.notifications.models import Notification

        self.assertEqual(sorted(c for c, app in get_commands().items() if app.startswith("apps.") and ("purge" in c or "delete" in c or "clean" in c)),
                         ["purge_notifications"])
        user, old = make_user("rafi", "Requester"), timezone.now() - timedelta(days=4000)
        with frozen(old):
            unread = Notification.objects.create(recipient=user, title="Example")
            AuditLog.objects.create(action="update", object_repr="Example")
            LoginHistory.objects.create(event="login", username_attempted="rafi")
        Notification.objects.filter(pk=unread.pk).update(created_at=old)
        call_command("purge_notifications", stdout=io.StringIO())
        self.assertEqual((Notification.objects.count(), AuditLog.objects.filter(object_repr="Example").count(), LoginHistory.objects.count()), (1, 1, 1))
