"""Command palette, keyboard shortcuts and bulk actions on the ticket list (UI/UX audit M6 and M7, Dec 2026).

M6: Ctrl/Cmd+K palette fed by the permission-filtered sidebar navigation (shell_tags.palette_data), "Open ticket
TKT-…" via ?q=<number>&go=1 (only tickets the user can see), "?" help dialog and "g" navigation, with a switch that
turns single-key shortcuts off (WCAG 2.1.4).
M7: organisation staff with change_ticket can assign, set priority or change status for up to 100 tickets at once.
Each ticket goes through the normal service in its own transaction; refusals are skipped and listed.
"""
import json
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from apps.audit_logs.models import AuditAction, AuditLog
from apps.tickets import services as ts
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
BULK = reverse("tickets:ticket_bulk")
LIST = reverse("tickets:ticket_list")


def make_user(username, role, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, first_name=username.title(),
                                    last_name="Example", **kw)
    user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


class Base(TestCase):
    def setUp(self):
        self.vendor = Vendor.objects.create(name="Acme Software", status="active")
        self.manager = make_user("mira", "Ticket Manager")
        self.support = make_user("sami", "Support Staff")
        self.requester = make_user("rafi", "Requester")
        self.vuser = make_user("vik", "Vendor User", vendor=self.vendor)
        self.auditor = make_user("aud", "Auditor")
        self.cat = Category.objects.create(name="Example category")

    def ticket(self, title="Example", requester=None):
        requester = requester or self.requester
        return ts.create_ticket(actor=requester, requester=requester, title=title, description="Example.", category=self.cat)

    def post(self, user, **data):
        self.client.force_login(user)
        return self.client.post(BULK, data)

    def msgs(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]


class BulkPermissionTests(Base):
    def test_actions_by_role(self):
        self.assertEqual(set(ts.bulk_actions(self.manager)["actions"]), {"assign", "priority", "status"})
        self.assertEqual(set(ts.bulk_actions(self.support)["actions"]), {"priority", "status"})
        for user in (self.requester, self.vuser, self.auditor):
            self.assertEqual(ts.bulk_actions(user), {}, user.username)

    def test_bar_only_for_staff(self):
        self.ticket()
        self.client.force_login(self.manager)
        html = self.client.get(LIST).content.decode()
        self.assertIn('id="bulkForm"', html)
        self.assertIn('form="bulkForm"', html)
        self.assertIn('<option value="assign">Assign</option>', html)
        self.client.force_login(self.support)
        html = self.client.get(LIST).content.decode()
        self.assertIn('id="bulkForm"', html)
        self.assertNotIn('<option value="assign">', html)
        for user in (self.requester, self.vuser, self.auditor):
            self.client.force_login(user)
            html = self.client.get(LIST).content.decode()
            self.assertNotIn("bulkForm", html, user.username)

    def test_checkboxes_have_visible_text_names(self):
        t = self.ticket()
        self.client.force_login(self.manager)
        html = self.client.get(LIST).content.decode()
        self.assertIn(f'<span class="visually-hidden">Select {t.number}</span>', html)
        self.assertIn("Select all tickets on this page", html)

    def test_refused_for_other_roles(self):
        t = self.ticket()
        for user in (self.requester, self.vuser, self.auditor):
            r = self.post(user, ids=[t.pk], action="priority", priority="high")
            self.assertEqual(r.status_code, 403, user.username)
        r = self.post(self.support, ids=[t.pk], action="assign", assignee=self.support.pk)
        self.assertEqual(r.status_code, 403)
        t.refresh_from_db()
        self.assertEqual(t.priority, "medium")
        self.assertIsNone(t.assignee)

    def test_get_not_allowed(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(BULK).status_code, 405)

    def test_only_visible_tickets_are_touched(self):
        role = Group.objects.create(name="Example editors")
        role.permissions.add(*Permission.objects.filter(content_type__app_label="tickets",
                                                        codename__in=["view_ticket", "change_ticket"]))
        editor = User.objects.create_user("eddie", email="eddie@example.test", password=PW)
        editor.groups.add(role)
        own = self.ticket("Own", requester=editor)
        other = self.ticket("Other")
        r = self.post(editor, ids=[own.pk, other.pk], action="priority", priority="high", next=LIST)
        own.refresh_from_db(); other.refresh_from_db()
        self.assertEqual((own.priority, other.priority), ("high", "medium"))
        self.assertTrue(any("could not be found or are not visible" in m for m in self.msgs(r)))


class BulkActionTests(Base):
    def test_assign_updates_each_ticket_with_audit(self):
        tickets = [self.ticket(f"T{i}") for i in range(3)]
        before = AuditLog.objects.filter(action=AuditAction.ASSIGN).count()
        r = self.post(self.manager, ids=[t.pk for t in tickets], action="assign", assignee=self.support.pk, next=LIST)
        self.assertRedirects(r, LIST, fetch_redirect_response=False)
        for t in tickets:
            t.refresh_from_db()
            self.assertEqual(t.assignee, self.support)
            self.assertEqual(t.status, Ticket.Status.OPEN)  # NEW becomes OPEN on assignment, as on the detail page
        self.assertEqual(AuditLog.objects.filter(action=AuditAction.ASSIGN).count(), before + 3)
        self.assertIn("3 updated.", self.msgs(r))

    def test_assign_vendor_user_sets_vendor(self):
        t = self.ticket()
        self.post(self.manager, ids=[t.pk], action="assign", assignee=self.vuser.pk)
        t.refresh_from_db()
        self.assertEqual((t.assignee, t.vendor), (self.vuser, self.vendor))

    def test_unassign(self):
        t = self.ticket()
        ts.assign_ticket(ticket=t, actor=self.manager, assignee=self.support, vendor=None)
        self.post(self.manager, ids=[t.pk], action="assign", assignee="none")
        t.refresh_from_db()
        self.assertIsNone(t.assignee)

    def test_unassignable_user_refused(self):
        t = self.ticket()
        r = self.post(self.manager, ids=[t.pk], action="assign", assignee=self.requester.pk)
        t.refresh_from_db()
        self.assertIsNone(t.assignee)
        self.assertTrue(any("Choose someone who can be assigned" in m for m in self.msgs(r)))

    def test_priority_counts_unchanged(self):
        a, b = self.ticket("A"), self.ticket("B")
        ts.update_ticket_details(ticket=b, actor=self.manager, title=b.title, description=b.description, category=b.category,
                                 subcategory=None, priority="high")
        r = self.post(self.support, ids=[a.pk, b.pk], action="priority", priority="high")
        a.refresh_from_db()
        self.assertEqual(a.priority, "high")
        self.assertIn("1 updated, 1 already set.", self.msgs(r))

    def test_resolve_needs_resolution_per_ticket(self):
        a, b = self.ticket("A"), self.ticket("B")
        r = self.post(self.manager, ids=[a.pk, b.pk], action="status", status="resolved")
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual((a.status, b.status), ("new", "new"))
        messages = self.msgs(r)
        self.assertIn("0 updated, 2 skipped.", messages)
        self.assertTrue(any(m.startswith(a.number + ": A resolution description is required") for m in messages))
        self.post(self.manager, ids=[a.pk, b.pk], action="status", status="resolved", note="Fixed by an example patch.")
        a.refresh_from_db()
        self.assertEqual((a.status, a.resolution), ("resolved", "Fixed by an example patch."))

    def test_one_refusal_does_not_undo_others(self):
        ok, closed = self.ticket("Open one"), self.ticket("Closed one")
        ts.change_status(ticket=closed, actor=self.manager, new_status="closed", resolution="Done.")
        r = self.post(self.manager, ids=[ok.pk, closed.pk], action="assign", assignee=self.support.pk)
        ok.refresh_from_db(); closed.refresh_from_db()
        self.assertEqual(ok.assignee, self.support)
        self.assertIsNone(closed.assignee)
        messages = self.msgs(r)
        self.assertIn("1 updated, 1 skipped.", messages)
        self.assertTrue(any(closed.number in m and "Reopen it first" in m for m in messages))

    def test_status_not_held_is_refused(self):
        role = Group.objects.create(name="Example status editors")
        role.permissions.add(*Permission.objects.filter(content_type__app_label="tickets",
                                                        codename__in=["view_ticket", "change_ticket", "view_all_tickets"]))
        editor = User.objects.create_user("stella", email="stella@example.test", password=PW)
        editor.groups.add(role)
        self.assertNotIn("status", ts.bulk_actions(editor)["actions"])
        t = self.ticket()
        r = self.post(editor, ids=[t.pk], action="status", status="closed", note="x")
        self.assertEqual(r.status_code, 403)

    def test_limit_and_empty_selection(self):
        t = self.ticket()
        r = self.post(self.manager, ids=[str(i) for i in range(1, ts.BULK_LIMIT + 2)], action="priority", priority="low")
        self.assertTrue(any(f"at most {ts.BULK_LIMIT}" in m for m in self.msgs(r)))
        t.refresh_from_db()
        self.assertEqual(t.priority, "medium")
        r = self.post(self.manager, action="priority", priority="low")
        self.assertIn("Select at least one ticket.", self.msgs(r))

    def test_unsafe_next_falls_back_to_list(self):
        t = self.ticket()
        r = self.post(self.manager, ids=[t.pk], action="priority", priority="low", next="https://evil.example.test/")
        self.assertRedirects(r, LIST, fetch_redirect_response=False)
        r = self.post(self.manager, ids=[t.pk], action="priority", priority="high", next=LIST + "?scope=open")
        self.assertRedirects(r, LIST + "?scope=open", fetch_redirect_response=False)


class PaletteTests(Base):
    def data(self, user):
        self.client.force_login(user)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        m = re.search(r'<script id="tv-palette-data" type="application/json">(.*?)</script>', html, re.S)
        self.assertIsNotNone(m)
        return json.loads(m.group(1)), html

    def test_items_follow_permissions(self):
        data, html = self.data(self.manager)
        labels = {i["label"] for i in data["items"]}
        self.assertTrue({"Dashboard", "Tickets", "New ticket", "Notifications", "My profile"} <= labels)
        self.assertEqual(data["search"]["tickets"], LIST)
        data, _ = self.data(self.requester)
        labels = {i["label"] for i in data["items"]}
        self.assertNotIn("Users", labels)
        self.assertNotIn("Audit log", labels)
        self.assertNotIn("Reports", labels)
        data, _ = self.data(self.vuser)
        self.assertNotIn("Reports", {i["label"] for i in data["items"]})

    def test_dialogs_and_switch_rendered(self):
        _, html = self.data(self.manager)
        self.assertIn('id="tvPalette"', html)
        self.assertIn('role="combobox"', html)
        self.assertIn('role="listbox"', html)
        self.assertIn('id="tvShortcuts"', html)
        self.assertIn('id="tvSingleKeys"', html)  # WCAG 2.1.4: single-key shortcuts can be turned off
        self.assertIn("data-palette-open", html)
        self.assertIn("data-shortcuts-open", html)

    def test_shortcut_list_follows_permissions(self):
        role = Group.objects.create(name="Example tickets only")
        role.permissions.add(*Permission.objects.filter(codename__in=["view_ticket"]))
        user = User.objects.create_user("tom", email="tom@example.test", password=PW)
        user.groups.add(role)
        _, html = self.data(user)
        dialog = html[html.index('id="tvShortcuts"'):]
        self.assertIn("<td>Tickets</td>", dialog)
        self.assertNotIn("<td>Knowledge base</td>", dialog)
        self.assertNotIn("<td>Incidents</td>", dialog)

    def test_not_on_sign_in_page(self):
        html = self.client.get(reverse("accounts:login")).content.decode()
        self.assertNotIn("tv-palette-data", html)

    def test_open_ticket_by_number(self):
        t = self.ticket()
        self.client.force_login(self.manager)
        r = self.client.get(LIST, {"q": t.number.lower(), "go": "1"})
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[t.pk]), fetch_redirect_response=False)
        self.assertEqual(self.client.get(LIST, {"q": t.number}).status_code, 200)  # without go=1: normal search

    def test_number_of_hidden_ticket_does_not_open(self):
        t = self.ticket("Hidden printer fault")
        other = make_user("ruby", "Requester")
        self.client.force_login(other)
        r = self.client.get(LIST, {"q": t.number, "go": "1"})
        self.assertRedirects(r, f"{LIST}?q={t.number}", fetch_redirect_response=False)  # falls back to a normal search
        self.assertNotContains(self.client.get(r.url), "Hidden printer fault")

    def test_single_key_shortcuts_respect_switch(self):
        js = (Path(settings.BASE_DIR) / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertIn('localStorage.getItem("tv-single-keys") !== "off"', js)
        self.assertIn('e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey || !window.tvSingleKeys()', js)
        self.assertIn("!window.tvSingleKeys()) { return; }", js)
