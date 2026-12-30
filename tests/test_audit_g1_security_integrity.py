"""Remediation phase G1 of the audit of 25 Dec 2026 (POST_PHASE_10_CHANGES section 71).

SEC-011 article text cannot freeze the server; SEC-012 the Django admin site follows the delegation limits; SEC-013 a
cached preview belongs to its own file; SEC-014 the visitor's address is the one the proxy saw; DB-009 slow work runs
outside the database transaction; DB-010 an action locks and re-reads the record before it checks it.
"""
import shutil
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock, skipUnless

from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.audit_logs.models import AuditLog, LoginHistory
from apps.audit_logs.services import get_client_ip
from apps.common import previews
from apps.common.locks import lock_and_refresh
from apps.incidents import services as incident_services
from apps.incidents.models import Incident, IncidentUpdate
from apps.knowledge_base.formatting import render_body
from apps.knowledge_base.models import KBArticle, KBAttachment, KBCategory
from apps.operations.models import JobRun
from apps.tickets import services
from apps.tickets.models import Category, Ticket, TicketAttachment, TicketComment, TicketHistory
from apps.vendors.models import Vendor, VendorDocument

PW = "Invented-Pass1!"


def make_user(name, role=None, **extra):
    user = User.objects.create_user(name, f"{name}@example.test", PW, **extra)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def text_file(name="note.txt"):
    return SimpleUploadedFile(name, b"invented text", content_type="text/plain")


# ====================================================================== SEC-011
class ArticleTextTests(SimpleTestCase):
    def test_hostile_text_is_quick(self):
        for name, text in {"brackets": "[" * 100_000, "labels": "[a](http://" * 10_000, "dots": "http://x" + "." * 100_000,
                           "bold": "**a" * 30_000, "ticks": "`" * 100_000, "stars": "*" * 100_000}.items():
            started = time.perf_counter()
            render_body(text)
            self.assertLess(time.perf_counter() - started, 3, name)  # 60,000 "[" took 20 s before

    def test_links_look_the_same(self):
        rel = 'rel="noopener noreferrer nofollow" target="_blank"'
        self.assertEqual(render_body("See [the guide](https://a.test/x) and https://b.test/y?z=1..."),
                         f'<p>See <a href="https://a.test/x" {rel}>the guide</a> and '
                         f'<a href="https://b.test/y?z=1" {rel}>https://b.test/y?z=1</a>...</p>')
        label = "a" * 300
        self.assertIn(f">{label}</a>", render_body(f"[{label}](https://a.test)"))
        self.assertIn("[x] [", render_body("[x] [y"))


# ====================================================================== SEC-012
class AdminSiteDelegationTests(TestCase):
    def setUp(self):
        self.helper_role = Group.objects.create(name="User helper")
        self.helper_role.permissions.set(Permission.objects.filter(content_type__app_label="accounts", codename__in=(
            "view_user", "change_user", "add_user", "delete_user", "assign_user_roles", "reset_user_password")))
        self.helper = make_user("helper", "User helper", is_staff=True)
        self.root = make_user("root", is_superuser=True, is_staff=True)
        self.boss = make_user("boss", "System Administrator")
        self.plain = make_user("plain")
        self.client.force_login(self.helper)

    def change(self, user, **extra):
        data = {"username": user.username, "email": user.email, "first_name": "New", "last_name": "", "is_active": "on",
                "employee_id": "", "designation": "", "phone": "", "department": "", "vendor": "", "last_login_0": "",
                "last_login_1": "", "date_joined_0": "2026-01-01", "date_joined_1": "00:00:00",
                "groups": list(user.groups.values_list("pk", flat=True)), **extra}
        return self.client.post(reverse("admin:accounts_user_change", args=[user.pk]), data)

    def test_nobody_can_make_himself_superuser_or_staff(self):
        perm = Permission.objects.get(codename="change_ticket", content_type__app_label="tickets")
        self.assertEqual(self.change(self.helper, is_superuser="on", user_permissions=[perm.pk]).status_code, 302)
        self.helper.refresh_from_db()
        self.assertEqual((self.helper.first_name, self.helper.is_superuser), ("New", False))
        self.assertFalse(self.helper.user_permissions.exists())
        self.change(self.plain, is_staff="on")
        self.plain.refresh_from_db()
        self.assertEqual((self.plain.first_name, self.plain.is_staff), ("New", False))

    def test_only_roles_within_the_own_permissions(self):
        page = self.client.get(reverse("admin:accounts_user_change", args=[self.plain.pk]))
        offered = set(page.context["adminform"].form.fields["groups"].queryset.values_list("name", flat=True))
        self.assertIn("User helper", offered)
        self.assertNotIn("System Administrator", offered)
        for name in ("is_superuser", "is_staff", "user_permissions"):
            self.assertNotIn(name, page.context["adminform"].form.fields)
        response = self.change(self.plain, groups=[Group.objects.get(name="System Administrator").pk])
        self.assertEqual(response.status_code, 200)  # refused by the form
        self.assertFalse(self.plain.groups.exists())

    def test_more_powerful_accounts_are_out_of_reach(self):
        self.assertEqual(self.change(self.boss).status_code, 403)
        new = {"password1": "Another-Pass-77!", "password2": "Another-Pass-77!", "usable_password": "true"}
        self.assertEqual(self.client.post(reverse("admin:auth_user_password_change", args=[self.boss.pk]), new).status_code, 403)
        self.assertEqual(self.client.post(reverse("admin:accounts_user_delete", args=[self.boss.pk]), {"post": "yes"}).status_code, 403)
        for name in ("accounts_user_change", "auth_user_password_change"):  # superusers are not even visible
            self.assertNotEqual(self.client.get(reverse(f"admin:{name}", args=[self.root.pk])).status_code, 200)
        self.client.post(reverse("admin:auth_user_password_change", args=[self.root.pk]), new)
        self.root.refresh_from_db()
        self.assertTrue(self.root.check_password(PW))

    def test_password_page_needs_the_reset_permission(self):
        url = reverse("admin:auth_user_password_change", args=[self.plain.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.helper_role.permissions.remove(Permission.objects.get(codename="reset_user_password"))
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_roles_follow_the_same_limits(self):
        self.helper_role.permissions.add(*Permission.objects.filter(
            content_type__app_label="auth", codename__in=("view_group", "change_group", "add_group", "delete_group")))
        strong = Group.objects.create(name="Strong")
        strong.permissions.add(Permission.objects.get(codename="view_systemstatus"))
        for role in (strong, Group.objects.get(name="Requester")):  # more than the helper holds; a default role
            url = reverse("admin:auth_group_change", args=[role.pk])
            self.assertEqual(self.client.post(url, {"name": "Taken over"}).status_code, 403, role.name)
        held = Permission.objects.get(codename="view_user")
        response = self.client.post(reverse("admin:auth_group_add"), {
            "name": "Sneaky", "permissions": [Permission.objects.get(codename="view_systemstatus").pk]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.post(reverse("admin:auth_group_add"), {"name": "Fine", "permissions": [held.pk]}).status_code, 302)
        self.assertFalse(Group.objects.filter(name="Sneaky").exists())

    def test_superusers_keep_everything(self):
        self.client.force_login(self.root)
        self.assertEqual(self.change(self.plain, is_staff="on", is_superuser="on").status_code, 302)
        self.plain.refresh_from_db()
        self.assertTrue(self.plain.is_staff and self.plain.is_superuser)
        page = self.client.get(reverse("admin:auth_group_change", args=[Group.objects.get(name="Requester").pk]))
        self.assertEqual(page.status_code, 200)


# ====================================================================== SEC-013, DB-009 (uploads)
class MediaCase(TestCase):
    def setUp(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        self.category = Category.objects.filter(parent=None).first()
        self.manager = make_user("tm", "Ticket Manager")
        self.requester = make_user("req", "Requester")

    def ticket(self, **extra):
        return services.create_ticket(actor=self.requester, requester=self.requester, title="Example", description="Text",
                                      category=self.category, **extra)


class PreviewCacheNameTests(MediaCase):
    def test_reused_record_number_never_shows_the_other_file(self):
        def fake_soffice(cmd, **kwargs):
            Path(cmd[cmd.index("--outdir") + 1], "source.pdf").write_bytes(b"%PDF-1.4 " + Path(cmd[-1]).read_bytes())
            return mock.Mock(returncode=0)

        def preview(attachment):
            response = self.client.get(reverse("tickets:attachment_preview", args=[attachment.pk]))
            return b"".join(response.streaming_content)

        def attach(content, **pk):
            return TicketAttachment.objects.create(ticket=ticket, file=SimpleUploadedFile("a.doc", content), size=9,
                                                   original_name="a.doc", content_type="application/msword", **pk)
        ticket = self.ticket()
        self.client.force_login(self.requester)
        with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run", side_effect=fake_soffice) as run:
            first = attach(b"FIRST FILE")
            self.assertIn(b"FIRST FILE", preview(first))
            number = first.pk
            TicketAttachment.objects.filter(pk=number).delete()  # as after a database-only restore
            second = attach(b"SECOND FILE", pk=number)
            self.assertIn(b"SECOND FILE", preview(second))
            self.assertIn(b"SECOND FILE", preview(second))
        self.assertEqual(run.call_count, 2)  # the second view of the second file came from the cache


class SlowWorkOutsideTransactionTests(MediaCase):
    """Inside a TestCase there are always open transactions; "outside" means: not one more than in the test itself."""

    def setUp(self):
        super().setUp()
        self.base = len(connection.atomic_blocks)
        self.seen = []

    def spy(self, target, real):
        def record(*args, **kwargs):
            self.seen.append(len(connection.atomic_blocks))
            return real(*args, **kwargs)
        patcher = mock.patch(target, side_effect=record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_outside(self, times=1):
        self.assertEqual(self.seen, [self.base] * times)
        self.seen.clear()

    def test_password_check_at_sign_in(self):
        from django.contrib.auth.hashers import check_password
        self.spy("django.contrib.auth.base_user.check_password", check_password)
        self.assertEqual(self.client.post(reverse("accounts:login"), {"username": "req", "password": PW}).status_code, 302)
        self.assert_outside()
        root = make_user("root", is_superuser=True, is_staff=True)
        response = Client().post(reverse("admin:login"), {"username": root.username, "password": PW})
        self.assertEqual(response.status_code, 302)
        self.assert_outside()
        self.assertEqual(LoginHistory.objects.filter(event="login").count(), 2)

    def test_uploads_are_checked_first(self):
        from apps.common.uploads import scan_upload
        self.spy("apps.common.uploads.scan_upload", scan_upload)
        ticket = self.ticket()
        self.client.force_login(self.requester)
        self.client.post(reverse("tickets:ticket_create"), {"title": "With file", "description": "d",
                                                            "category": self.category.pk, "file": text_file()})
        self.assert_outside()
        self.client.post(reverse("tickets:ticket_comment", args=[ticket.pk]), {"body": "Hello", "file": text_file()})
        self.assert_outside()
        self.assertEqual(TicketAttachment.objects.count(), 2)
        author = make_user("author", "Ticket Manager")
        self.client.force_login(author)
        article = {"title": "Guide", "article_type": "faq", "category": KBCategory.objects.first().pk, "summary": "s",
                   "body": "text", "audience": "everyone", "file": text_file()}
        self.client.post(reverse("kb:article_create"), article)
        self.assert_outside()
        self.client.post(reverse("kb:article_edit", args=[KBArticle.objects.get().pk]), {**article, "body": "new", "file": text_file()})
        self.assert_outside()
        self.assertEqual((KBAttachment.objects.count(), KBArticle.objects.get().body), (2, "new"))
        self.client.force_login(make_user("vm", "Vendor Manager"))
        vendor = Vendor.objects.create(name="Example Vendor", status="active")
        self.client.post(reverse("vendors:document_create", args=[vendor.pk]), {
            "title": "Paper", "doc_type": VendorDocument._meta.get_field("doc_type").choices[0][0], "file": text_file()})
        self.assert_outside()
        self.assertEqual(VendorDocument.objects.count(), 1)

    def test_manual_sla_check(self):
        from apps.sla.services import run_check
        self.spy("apps.sla.services.run_check", run_check)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.post(reverse("sla:run_check")).status_code, 302)
        self.assert_outside()
        self.assertEqual(JobRun.objects.get(name="check_sla").status, JobRun.Status.OK)

    def test_a_failing_save_still_leaves_nothing_behind(self):
        """Change and audit entry are saved together or not at all, also without the request transaction."""
        ticket = self.ticket()
        vendor = Vendor.objects.create(name="Example Vendor", status="active")
        article = KBArticle.objects.create(title="Guide", slug="guide", summary="s", body="old", author=self.manager,
                                           category=KBCategory.objects.first())
        root = make_user("root", is_superuser=True)
        self.client.raise_request_exception = False
        self.client.force_login(root)
        doc_type = VendorDocument._meta.get_field("doc_type").choices[0][0]
        text = {"title": "Guide", "article_type": "faq", "category": KBCategory.objects.first().pk, "summary": "s",
                "body": "new", "audience": "everyone"}
        requests = (
            ("apps.tickets.services.log_action", reverse("tickets:ticket_create"),
             {"title": "T", "description": "d", "category": self.category.pk, "priority": "low"}),
            ("apps.tickets.services.log_action", reverse("tickets:ticket_comment", args=[ticket.pk]), {"body": "Hello"}),
            ("apps.knowledge_base.services.log_action", reverse("kb:article_create"), text),
            ("apps.knowledge_base.services.log_action", reverse("kb:article_edit", args=[article.pk]), text),
            ("apps.vendors.views.log_changes", reverse("vendors:document_create", args=[vendor.pk]),
             {"title": "Paper", "doc_type": doc_type, "file": text_file()}))
        entries = AuditLog.objects.count()
        for target, url, data in requests:
            with mock.patch(target, side_effect=RuntimeError("invented failure")):
                self.assertEqual(self.client.post(url, data).status_code, 500, url)
        article.refresh_from_db()
        self.assertEqual((Ticket.objects.count(), TicketComment.objects.count(), KBArticle.objects.count(), article.body,
                          VendorDocument.objects.count(), AuditLog.objects.count()), (1, 0, 1, "old", 0, entries))

    @override_settings(LOGIN_FAILURE_LIMIT=3)
    def test_right_guess_does_not_count_once_the_limit_was_reached_meanwhile(self):
        def failures_arrive(*args, **kwargs):  # other guesses for the same name finish while this one is checked
            for _ in range(3):
                LoginHistory.objects.create(username_attempted="req", event="login_failed")
            return True
        with mock.patch("django.contrib.auth.base_user.check_password", side_effect=failures_arrive):
            response = self.client.post(reverse("accounts:login"), {"username": "req", "password": PW})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(LoginHistory.objects.filter(event="login_blocked").count(), 1)


# ====================================================================== SEC-014
class ClientAddressTests(TestCase):
    def address(self, header, remote="127.0.0.1"):
        return get_client_ip(RequestFactory().get("/", REMOTE_ADDR=remote, HTTP_X_FORWARDED_FOR=header))

    @override_settings(AUDIT_TRUST_X_FORWARDED_FOR=True)
    def test_the_entry_the_proxy_added_counts(self):
        self.assertEqual(self.address("10.1.1.5"), "10.1.1.5")
        self.assertEqual(self.address("203.0.113.9, 10.1.1.5"), "10.1.1.5")  # the first one was typed by the visitor
        self.assertEqual(self.address("203.0.113.9, 10.1.1.5:51234"), "10.1.1.5")  # IIS adds the port
        self.assertEqual(self.address("[2001:db8::7]:51234"), "2001:db8::7")
        self.assertEqual(self.address("2001:db8::7"), "2001:db8::7")
        self.assertEqual(self.address("10.1.1.5, rubbish"), "127.0.0.1")
        self.assertEqual(self.address(""), "127.0.0.1")

    def test_header_is_ignored_unless_trusted(self):
        self.assertEqual(self.address("10.1.1.5"), "127.0.0.1")

    @override_settings(AUDIT_TRUST_X_FORWARDED_FOR=True, LOGIN_IP_FAILURE_LIMIT=5)
    def test_changing_the_header_does_not_escape_the_lockout(self):
        for i in range(8):
            self.client.post(reverse("accounts:login"), {"username": f"nobody{i}", "password": "x"},
                             HTTP_X_FORWARDED_FOR=f"203.0.113.{i}, 10.1.1.5")
        self.assertEqual(LoginHistory.objects.filter(event="login_blocked").count(), 3)


# ====================================================================== DB-010
class StaleRecordTests(MediaCase):
    """The second person works with a copy read before the first one's change (both databases)."""

    def setUp(self):
        super().setUp()
        self.first, self.second = make_user("s1", "Support Staff"), make_user("s2", "Support Staff")

    def test_ticket_actions_check_the_current_values(self):
        stale = Ticket.objects.get(pk=self.ticket().pk)
        services.take_ticket(ticket=Ticket.objects.get(pk=stale.pk), actor=self.first)
        with self.assertRaisesMessage(ValidationError, "This ticket is already assigned."):
            services.take_ticket(ticket=stale, actor=self.second)
        stale = Ticket.objects.get(pk=stale.pk)
        services.change_status(ticket=Ticket.objects.get(pk=stale.pk), actor=self.manager, new_status="resolved", resolution="Done")
        with self.assertRaisesMessage(ValidationError, "cannot be changed to pending"):
            services.change_status(ticket=stale, actor=self.manager, new_status="pending")
        stale = Ticket.objects.get(pk=stale.pk)
        services.change_status(ticket=Ticket.objects.get(pk=stale.pk), actor=self.manager, new_status="closed")
        copies = [Ticket.objects.get(pk=stale.pk) for _ in range(4)]
        for copy in copies:
            copy.status = "resolved"  # what the second person's page still said
        with self.assertRaisesMessage(ValidationError, "already has this status"):
            services.change_status(ticket=copies[0], actor=self.manager, new_status="closed")
        with self.assertRaisesMessage(ValidationError, "closed"):
            services.add_comment(ticket=copies[1], author=self.manager, body="late")
        with self.assertRaisesMessage(ValidationError, "closed"):
            services.assign_ticket(ticket=copies[2], actor=self.manager, assignee=self.second, vendor=None)
        with self.assertRaisesMessage(ValidationError, "closed"):
            services.update_ticket_details(ticket=copies[3], actor=self.manager, title="x", description="y",
                                           category=self.category, subcategory=None, priority="low")
        ticket = Ticket.objects.get(pk=stale.pk)
        self.assertEqual((ticket.assignee, ticket.status, ticket.comments.count()), (self.first, "closed", 0))
        self.assertEqual(ticket.history.filter(field="status", new_value="Closed").count(), 1)

    def test_incident_actions_check_the_current_values(self):
        incident = incident_services.declare_incident(actor=self.manager, title="Example", description="d")
        stale = Incident.objects.get(pk=incident.pk)
        incident_services.take_incident(incident=Incident.objects.get(pk=incident.pk), actor=self.first)
        with self.assertRaisesMessage(ValidationError, "already has an owner"):
            incident_services.take_incident(incident=stale, actor=self.second)
        stale = Incident.objects.get(pk=incident.pk)
        incident_services.change_status(incident=Incident.objects.get(pk=incident.pk), actor=self.manager,
                                        new_status="resolved", resolution_notes="Done")
        with self.assertRaisesMessage(ValidationError, "already has this status"):
            incident_services.change_status(incident=stale, actor=self.manager, new_status="resolved", resolution_notes="x")
        incident.refresh_from_db()
        self.assertEqual((incident.owner, incident.resolution_notes), (self.first, "Done"))

    def test_locking_costs_one_query_and_keeps_loaded_records(self):
        ticket = services.visible_tickets(self.manager).get(pk=self.ticket().pk)
        with self.assertNumQueries(1):
            lock_and_refresh(ticket)
            self.assertEqual((ticket.category, ticket.requester, ticket.assignee), (self.category, self.requester, None))
        Ticket.objects.filter(pk=ticket.pk).update(assignee=self.first)
        self.assertEqual(lock_and_refresh(ticket).assignee, self.first)

    def test_same_category_name_shows_the_normal_message(self):
        self.client.force_login(make_user("adm", "System Administrator"))
        for model, url in ((Category, "tickets:category_create"), (KBCategory, "kb:category_create")):
            real, calls = model.validate_constraints, []

            def rival_is_quicker(self, *args, _real=real, _model=model, _calls=calls, **kwargs):
                _calls.append(1)
                if len(_calls) == 1:  # the form's check finds nothing; then somebody else saves the name
                    _model.objects.create(name="Race")
                    return None
                return _real(self, *args, **kwargs)
            with mock.patch.object(model, "validate_constraints", rival_is_quicker):
                response = self.client.post(reverse(url), {"name": "race", "is_active": "on"})
            self.assertContains(response, "A category with this name already exists.")
            self.assertEqual(model.objects.filter(name__iexact="race").count(), 1)


@skipUnless(connection.vendor == "postgresql", "needs several writers at the same moment (PostgreSQL)")
class SimultaneousActionTests(TransactionTestCase):
    """Real connections, released at the same moment. Before: 29 of 30 tickets taken by more than one person."""
    ROUNDS = 10

    def setUp(self):
        self.people = [make_user(f"p{i}", is_superuser=True) for i in range(4)]
        self.category = Category.objects.create(name="Example")

    def together(self, *calls):
        barrier, results = threading.Barrier(len(calls)), [None] * len(calls)

        def work(i, call):
            try:
                barrier.wait(10)
                results[i] = call() or "ok"
            except ValidationError as exc:
                results[i] = exc
            except Exception as exc:  # noqa: BLE001 - shown by the assertion
                results[i] = repr(exc)
            finally:
                connection.close()
        threads = [threading.Thread(target=work, args=(i, c)) for i, c in enumerate(calls)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertFalse([r for r in results if isinstance(r, str) and r != "ok"], results)
        return sum(not isinstance(r, ValidationError) for r in results)

    def ticket(self, **values):
        ticket = services.create_ticket(actor=self.people[0], requester=self.people[0], title="T", description="d",
                                        category=self.category)
        Ticket.objects.filter(pk=ticket.pk).update(**values)
        return ticket.pk

    def test_only_one_person_takes_a_ticket(self):
        for _ in range(self.ROUNDS):
            pk = self.ticket(status="new")
            done = self.together(*[lambda p=p: services.take_ticket(ticket=Ticket.objects.get(pk=pk), actor=p) for p in self.people])
            self.assertEqual((done, TicketHistory.objects.filter(ticket=pk, field="assignee").count()), (1, 1))

    def test_status_changes_follow_each_other(self):
        a, b = self.people[:2]
        for _ in range(self.ROUNDS):
            pk = self.ticket(status="in_progress")
            self.together(lambda: services.change_status(ticket=Ticket.objects.get(pk=pk), actor=a, new_status="resolved", resolution="x"),
                          lambda: services.change_status(ticket=Ticket.objects.get(pk=pk), actor=b, new_status="pending"))
            ticket = Ticket.objects.get(pk=pk)
            self.assertEqual((ticket.status, bool(ticket.resolved_at)), ("resolved", True))
            done = self.together(*[lambda p=p: services.change_status(ticket=Ticket.objects.get(pk=pk), actor=p, new_status="closed") for p in (a, b)])
            self.assertEqual((done, TicketHistory.objects.filter(ticket=pk, new_value="Closed").count()), (1, 1))

    def test_only_one_person_takes_an_incident(self):
        for _ in range(self.ROUNDS):
            pk = incident_services.declare_incident(actor=self.people[0], title="I", description="d").pk
            done = self.together(*[lambda p=p: incident_services.take_incident(incident=Incident.objects.get(pk=pk), actor=p)
                                   for p in self.people])
            self.assertEqual((done, IncidentUpdate.objects.filter(incident=pk, field="owner").count()), (1, 1))

    def test_new_category_typed_by_two_people(self):
        def raise_ticket(person):
            client = Client()
            client.force_login(person)
            return client.post(reverse("tickets:ticket_create"), {"title": "T", "description": "d", "priority": "low",
                                                                  "new_category": "Brand new"}).status_code
        self.together(*[lambda p=p: raise_ticket(p) for p in self.people])
        self.assertEqual((Category.objects.filter(name="Brand new").count(), Ticket.objects.count()), (1, 4))
