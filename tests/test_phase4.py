import shutil
import tempfile
from datetime import date
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.audit_logs.models import AuditAction, AuditLog, ImmutableRecordError
from apps.tickets import services
from apps.tickets.models import Category, Ticket, TicketAttachment, TicketComment, TicketCounter, TicketHistory
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
S = Ticket.Status


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def cat(name="Software issue"):
    return Category.objects.get(name=name, parent__isnull=True)


def sub(name="Bug / error"):
    return Category.objects.get(name=name, parent__isnull=False)


def new_ticket(requester, actor=None, title="Printer reports fail", **kw):
    kw.setdefault("category", cat())
    return services.create_ticket(actor=actor or requester, requester=requester, title=title,
                                  description="Details of the problem", **kw)


def pdf(name="evidence.pdf", content=PDF):
    return SimpleUploadedFile(name, content, content_type="application/octet-stream")


class MediaTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp()
        cls._override = override_settings(MEDIA_ROOT=cls._tmp)
        cls._override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._override.disable()
        shutil.rmtree(cls._tmp, ignore_errors=True)


def logs(**kw):
    return AuditLog.objects.filter(**kw)


# ------------------------------------------------------------------ models
class CategoryModelTests(TestCase):
    def test_seeded_categories(self):
        self.assertTrue(Category.objects.filter(parent__isnull=True).count() >= 5)
        self.assertEqual(sub().parent, cat())

    def test_unique_names(self):
        with self.assertRaises(ValidationError):
            Category(name="software ISSUE").full_clean()
        Category.objects.create(name="Other", parent=None)
        a, b = cat("Hardware"), cat("Network")
        Category.objects.create(name="Same", parent=a)
        Category.objects.create(name="Same", parent=b)  # same name under another parent is fine
        with self.assertRaises(IntegrityError), transaction.atomic():
            Category.objects.create(name="same", parent=a)

    def test_only_two_levels(self):
        with self.assertRaises(ValidationError):
            Category(name="Too deep", parent=sub()).full_clean()
        top = cat()
        top.parent = cat("Hardware")
        with self.assertRaises(ValidationError):  # has children, cannot become a subcategory
            top.full_clean()
        with self.assertRaises(ValidationError):
            c = cat("Hardware")
            c.parent = c
            c.full_clean()

    def test_ticket_requires_matching_subcategory(self):
        u = make_user("req", "Requester")
        t = new_ticket(u)
        t.subcategory = sub("Delivery delay")  # belongs to Vendor issue
        with self.assertRaises(ValidationError):
            t.clean()


# ------------------------------------------------------------------ services
class NumberingTests(TestCase):
    def test_sequential_numbers_and_year_rollover(self):
        u = make_user("req", "Requester")
        with mock.patch("apps.tickets.services.timezone.localdate", return_value=date(2030, 5, 1)):
            a, b = new_ticket(u), new_ticket(u)
        self.assertEqual((a.number, b.number), ("TKT-2030-000001", "TKT-2030-000002"))
        with mock.patch("apps.tickets.services.timezone.localdate", return_value=date(2031, 1, 1)):
            c = new_ticket(u)
        self.assertEqual(c.number, "TKT-2031-000001")
        self.assertEqual(TicketCounter.objects.get(year=2030).last_number, 2)

    def test_number_is_unique_and_not_editable(self):
        u = make_user("req", "Requester")
        t = new_ticket(u)
        self.assertFalse(Ticket._meta.get_field("number").editable)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Ticket.objects.create(number=t.number, title="x", description="x", category=cat(), requester=u)


class CreateTicketServiceTests(MediaTestCase):
    def test_create_records_history_and_audit(self):
        u = make_user("req", "Requester")
        t = new_ticket(u, subcategory=sub(), priority="high")
        self.assertEqual((t.status, t.requester, t.created_by, t.priority), (S.NEW, u, u, "high"))
        h = t.history.get()
        self.assertEqual((h.field, h.new_value, h.actor_username), ("status", "New", "req"))
        log = logs(action="create", object_id=str(t.pk)).get()
        self.assertEqual(log.object_repr, t.number)
        self.assertEqual(log.changes["subcategory"], [None, "Bug / error"])

    def test_create_on_behalf_keeps_creator(self):
        staff, req = make_user("sup", "Support Staff"), make_user("req", "Requester")
        t = new_ticket(req, actor=staff)
        self.assertEqual((t.requester, t.created_by), (req, staff))

    def test_history_is_append_only(self):
        t = new_ticket(make_user("req", "Requester"))
        h = t.history.get()
        with self.assertRaises(ImmutableRecordError):
            h.delete()
        h.new_value = "x"
        with self.assertRaises(ImmutableRecordError):
            h.save()
        with self.assertRaises(ImmutableRecordError):
            TicketHistory.objects.all().update(new_value="x")


class WorkflowTests(MediaTestCase):
    def setUp(self):
        self.req = make_user("req", "Requester")
        self.staff = make_user("sup", "Support Staff")
        self.t = new_ticket(self.req)

    def go(self, status, **kw):
        return services.change_status(ticket=self.t, actor=self.staff, new_status=status, **kw)

    def test_normal_lifecycle_with_timestamps(self):
        self.go(S.IN_PROGRESS)
        self.go(S.PENDING)
        self.go(S.OPEN)
        self.go(S.RESOLVED, resolution="Restarted the report service")
        self.t.refresh_from_db()
        self.assertEqual((self.t.status, self.t.resolution), (S.RESOLVED, "Restarted the report service"))
        self.assertIsNotNone(self.t.resolved_at)
        self.assertIsNone(self.t.closed_at)
        self.go(S.CLOSED)
        self.t.refresh_from_db()
        self.assertIsNotNone(self.t.closed_at)
        self.assertEqual(logs(action="status_change", object_id=str(self.t.pk)).count(), 5)
        fields = list(self.t.history.values_list("field", flat=True))
        self.assertIn("resolution", fields)

    def test_resolution_required(self):
        with self.assertRaises(ValidationError):
            self.go(S.RESOLVED)
        with self.assertRaises(ValidationError):
            self.go(S.CLOSED, resolution="   ")
        self.go(S.CLOSED, resolution="Duplicate of another ticket")  # new -> closed allowed with resolution
        self.t.refresh_from_db()
        self.assertIsNotNone(self.t.resolved_at)

    def test_invalid_transitions(self):
        for start, target in [(S.NEW, S.REOPENED), (S.OPEN, S.NEW), (S.RESOLVED, S.IN_PROGRESS), (S.CLOSED, S.IN_PROGRESS)]:
            t = new_ticket(self.req)
            Ticket.objects.filter(pk=t.pk).update(status=start)
            t.refresh_from_db()
            with self.assertRaises(ValidationError, msg=f"{start}->{target}"):
                services.change_status(ticket=t, actor=self.staff, new_status=target, resolution="x", reason="x")
        with self.assertRaises(ValidationError):
            self.go(S.NEW)  # same status

    def test_reopen_needs_reason_and_resets_state(self):
        self.go(S.CLOSED, resolution="Done")
        with self.assertRaises(ValidationError):
            self.go(S.REOPENED)
        self.go(S.REOPENED, reason="Still failing on Monday")
        self.t.refresh_from_db()
        self.assertEqual(self.t.status, S.REOPENED)
        self.assertIsNone(self.t.resolved_at)
        self.assertIsNone(self.t.closed_at)
        self.assertEqual(self.t.resolution, "Done")  # earlier resolution kept for reference
        self.assertTrue(self.t.comments.filter(body="Reopened: Still failing on Monday", is_internal=False).exists())
        self.assertEqual(logs(action="reopen", object_id=str(self.t.pk)).count(), 1)
        self.go(S.IN_PROGRESS)  # work resumes

    def test_allowed_choices_follow_permissions(self):
        values = lambda u: {v for v, _ in services.allowed_status_choices(u, self.t)}
        self.assertEqual(values(self.staff), {"open", "in_progress", "pending", "resolved", "closed"})
        self.assertEqual(values(self.req), {"resolved", "closed"})  # requester: close_ticket but no change_ticket
        self.assertEqual(values(make_user("aud", "Auditor")), set())
        Ticket.objects.filter(pk=self.t.pk).update(status=S.CLOSED)
        self.t.refresh_from_db()
        self.assertEqual(values(self.req), {"reopened"})
        self.assertEqual(values(self.staff), {"reopened"})


class AssignmentTests(MediaTestCase):
    def setUp(self):
        self.req = make_user("req", "Requester")
        self.tm = make_user("tm", "Ticket Manager")
        self.staff = make_user("sup", "Support Staff")
        self.t = new_ticket(self.req)
        self.vendor = Vendor.objects.create(name="Acme", status="active")

    def test_assignable_users(self):
        make_user("gone", "Support Staff", is_active=False)
        root = User.objects.create_superuser("root", "root@example.test", PW)
        names = set(services.assignable_users(self.tm).values_list("username", flat=True))
        self.assertEqual(names, {"tm", "sup"})
        self.assertIn("root", set(services.assignable_users(root).values_list("username", flat=True)))

    def test_assign_opens_new_ticket_and_records_everything(self):
        changes = services.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.staff, vendor=self.vendor)
        self.t.refresh_from_db()
        self.assertEqual((self.t.assignee, self.t.vendor, self.t.status), (self.staff, self.vendor, S.OPEN))
        self.assertEqual(set(changes), {"assignee", "vendor", "status"})
        self.assertEqual({h.field for h in self.t.history.all()}, {"status", "assignee", "vendor"})
        log = logs(action="assign", object_id=str(self.t.pk)).get()
        self.assertEqual(log.changes["assignee"], [None, "sup"])

    def test_reassign_and_unassign(self):
        services.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.staff, vendor=None)
        services.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.tm, vendor=None)
        self.assertEqual(self.t.history.filter(field="assignee").count(), 2)
        self.assertEqual(self.t.history.filter(field="assignee").last().old_value, "sup")
        services.assign_ticket(ticket=self.t, actor=self.tm, assignee=None, vendor=None)
        self.t.refresh_from_db()
        self.assertIsNone(self.t.assignee)
        self.assertEqual(self.t.status, S.OPEN)  # unassigning does not change status
        self.assertEqual(services.assign_ticket(ticket=self.t, actor=self.tm, assignee=None, vendor=None), {})

    def test_validation(self):
        with self.assertRaises(ValidationError):
            services.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.req, vendor=None)
        inactive = Vendor.objects.create(name="Dormant", status="inactive")
        with self.assertRaises(ValidationError):
            services.assign_ticket(ticket=self.t, actor=self.tm, assignee=None, vendor=inactive)
        Ticket.objects.filter(pk=self.t.pk).update(status=S.CLOSED)
        self.t.refresh_from_db()
        with self.assertRaises(ValidationError):
            services.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.staff, vendor=None)
        self.t.refresh_from_db()
        self.assertIsNone(self.t.assignee)

    def test_failed_validation_rolls_back_partial_changes(self):
        inactive = Vendor.objects.create(name="Dormant", status="inactive")
        with self.assertRaises(ValidationError):
            services.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.staff, vendor=inactive)
        self.t.refresh_from_db()
        self.assertIsNone(self.t.assignee)
        self.assertEqual(self.t.history.filter(field="assignee").count(), 0)
        self.assertEqual(logs(action="assign").count(), 0)


class VisibilityTests(TestCase):
    def test_visibility_per_role(self):
        r1, r2 = make_user("r1", "Requester"), make_user("r2", "Requester")
        sup, tm, aud, vm = (make_user("sup", "Support Staff"), make_user("tm", "Ticket Manager"),
                            make_user("aud", "Auditor"), make_user("vm", "Vendor Manager"))
        t1, t2 = new_ticket(r1), new_ticket(r2)
        on_behalf = new_ticket(r2, actor=r1)
        ids = lambda u: set(services.visible_tickets(u).values_list("pk", flat=True))
        self.assertEqual(ids(r1), {t1.pk, on_behalf.pk})
        self.assertEqual(ids(r2), {t2.pk, on_behalf.pk})
        everything = {t1.pk, t2.pk, on_behalf.pk}
        for u in (sup, tm, aud, vm):
            self.assertEqual(ids(u), everything)
        plain = User.objects.create_user("plain", password=PW)
        self.assertEqual(ids(plain), set())
        t1.assignee = plain
        t1.save()
        self.assertEqual(ids(plain), {t1.pk})  # assignees always see their tickets


class CommentServiceTests(MediaTestCase):
    def setUp(self):
        self.req, self.staff = make_user("req", "Requester"), make_user("sup", "Support Staff")
        self.t = new_ticket(self.req)

    def test_internal_notes_hidden_from_requester(self):
        services.add_comment(ticket=self.t, author=self.staff, body="Visible to all")
        services.add_comment(ticket=self.t, author=self.staff, body="Secret note", is_internal=True)
        self.assertEqual([c.body for c in services.visible_comments(self.req, self.t)], ["Visible to all"])
        self.assertEqual(len(services.visible_comments(self.staff, self.t)), 2)
        self.assertEqual(len(services.visible_comments(make_user("aud", "Auditor"), self.t)), 2)
        self.assertEqual(len(services.visible_comments(make_user("vm", "Vendor Manager"), self.t)), 1)

    def test_audit_entry_does_not_store_comment_text(self):
        services.add_comment(ticket=self.t, author=self.staff, body="Customer phone is 01712345678", is_internal=True)
        log = logs(action="comment", object_id=str(self.t.pk)).get()
        self.assertEqual(log.changes["visibility"], [None, "internal note"])
        self.assertNotIn("01712345678", str(log.changes))

    def test_closed_ticket_rejects_comments(self):
        services.change_status(ticket=self.t, actor=self.staff, new_status=S.CLOSED, resolution="Done")
        with self.assertRaises(ValidationError):
            services.add_comment(ticket=self.t, author=self.req, body="hello?")

    def test_comment_touches_ticket(self):
        before = Ticket.objects.get(pk=self.t.pk).updated_at
        services.add_comment(ticket=self.t, author=self.staff, body="ping")
        self.assertGreater(Ticket.objects.get(pk=self.t.pk).updated_at, before)


class UpdateDetailsServiceTests(TestCase):
    def setUp(self):
        self.req, self.staff = make_user("req", "Requester"), make_user("sup", "Support Staff")
        self.t = new_ticket(self.req, subcategory=sub())

    def update(self, **over):
        data = dict(title=self.t.title, description=self.t.description, category=self.t.category,
                    subcategory=self.t.subcategory, priority=self.t.priority)
        data.update(over)
        return services.update_ticket_details(ticket=self.t, actor=self.staff, **data)

    def test_diff_history_and_audit(self):
        changes = self.update(title="New title", priority="critical", description="Rewritten text")
        self.assertEqual(set(changes), {"title", "priority", "description"})
        self.assertEqual(changes["priority"], ["Medium", "Critical"])
        self.assertEqual(changes["description"], ["(changed)", "(changed)"])  # long text is not copied to the audit log
        self.assertEqual({h.field for h in self.t.history.exclude(field="status")}, {"title", "priority", "description"})
        self.assertEqual(logs(action="update", object_id=str(self.t.pk)).count(), 1)

    def test_no_change_no_records(self):
        self.assertEqual(self.update(), {})
        self.assertEqual(logs(action="update").count(), 0)

    def test_mismatched_subcategory_rejected_and_rolled_back(self):
        with self.assertRaises(ValidationError):
            self.update(title="Changed", subcategory=sub("Delivery delay"))
        self.assertEqual(Ticket.objects.get(pk=self.t.pk).title, "Printer reports fail")
        self.assertEqual(self.t.history.filter(field="title").count(), 0)

    def test_closed_ticket_cannot_be_edited(self):
        services.change_status(ticket=self.t, actor=self.staff, new_status=S.CLOSED, resolution="x")
        with self.assertRaises(ValidationError):
            self.update(title="Nope")


class VendorStatsTests(TestCase):
    def test_vendor_ticket_stats(self):
        tm, req = make_user("tm", "Ticket Manager"), make_user("req", "Requester")
        v = Vendor.objects.create(name="Acme", status="active")
        t1, t2, t3 = new_ticket(req, priority="critical"), new_ticket(req), new_ticket(req)
        for t in (t1, t2, t3):
            services.assign_ticket(ticket=t, actor=tm, assignee=tm, vendor=v)
        services.change_status(ticket=t2, actor=tm, new_status=S.RESOLVED, resolution="ok")
        services.change_status(ticket=t3, actor=tm, new_status=S.CLOSED, resolution="ok")
        stats = services.vendor_ticket_stats(v, tm)
        self.assertEqual(stats, {"total": 3, "active": 1, "resolved": 1, "closed": 1, "critical": 1})


# ------------------------------------------------------------------ roles
class RoleGrantTests(TestCase):
    def codes(self, role):
        return set(Group.objects.get(name=role).permissions.filter(content_type__app_label="tickets").values_list("codename", flat=True))

    def test_grants(self):
        staff = self.codes("System Administrator")
        self.assertEqual(self.codes("Ticket Manager"), staff)
        self.assertEqual(self.codes("Support Staff"), staff - {"assign_ticket", "change_category", "approve_ticket"})
        self.assertIn("approve_ticket", staff)  # tickets/0007: approving vendor-raised tickets
        self.assertEqual(self.codes("Requester"), {"view_ticket", "add_ticket", "close_ticket", "resolve_ticket", "reopen_ticket",
                                                   "add_ticketcomment", "view_ticketattachment", "add_ticketattachment"})
        self.assertEqual(self.codes("Vendor Manager"), {"view_ticket", "view_all_tickets", "view_ticketattachment", "view_category"})
        self.assertEqual(self.codes("Auditor"), {"view_ticket", "view_all_tickets", "view_ticketattachment", "view_category", "view_internal_note"})

    def test_nobody_can_delete_and_requester_is_limited(self):
        for role in Group.objects.values_list("name", flat=True):
            self.assertFalse({c for c in self.codes(role) if c.startswith("delete_")}, role)
        req = self.codes("Requester")
        for forbidden in ["view_all_tickets", "view_internal_note", "add_internal_note", "assign_ticket", "change_ticket"]:
            self.assertNotIn(forbidden, req)


# ------------------------------------------------------------------ views: access
class AccessTests(MediaTestCase):
    def setUp(self):
        self.r1, self.r2 = make_user("r1", "Requester"), make_user("r2", "Requester")
        self.sup, self.tm = make_user("sup", "Support Staff"), make_user("tm", "Ticket Manager")
        self.aud, self.vm = make_user("aud", "Auditor"), make_user("vm", "Vendor Manager")
        self.t1, self.t2 = new_ticket(self.r1, title="Ticket of r1"), new_ticket(self.r2, title="Ticket of r2")
        services.add_comment(ticket=self.t1, author=self.sup, body="Public reply")
        services.add_comment(ticket=self.t1, author=self.sup, body="Confidential internal remark", is_internal=True)

    def login(self, name):
        self.client.login(username=name, password=PW)

    def test_anonymous_redirected(self):
        for url in [reverse("tickets:ticket_list"), reverse("tickets:ticket_create"),
                    reverse("tickets:ticket_detail", args=[self.t1.pk]), reverse("tickets:category_list")]:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertIn(reverse("accounts:login"), r["Location"])

    def test_requester_sees_only_own_tickets(self):
        self.login("r1")
        r = self.client.get(reverse("tickets:ticket_list"))
        self.assertEqual([t.number for t in r.context["tickets"]], [self.t1.number])
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[self.t2.pk])).status_code, 404)
        for name in ["ticket_edit", "ticket_assign", "ticket_take", "ticket_status", "ticket_comment"]:
            self.assertEqual(self.client.post(reverse(f"tickets:{name}", args=[self.t2.pk])).status_code in (403, 404), True, name)

    def test_requester_cannot_see_internal_notes_anywhere(self):
        self.login("r1")
        r = self.client.get(reverse("tickets:ticket_detail", args=[self.t1.pk]))
        self.assertContains(r, "Public reply")
        self.assertNotContains(r, "Confidential internal remark")
        self.assertNotContains(r, "Internal note (hidden")  # no internal checkbox for requesters
        self.assertNotIn("assign_form", r.context)

    def test_staff_roles_see_internal_notes(self):
        for name in ["sup", "tm", "aud"]:
            self.login(name)
            self.assertContains(self.client.get(reverse("tickets:ticket_detail", args=[self.t1.pk])), "Confidential internal remark")
        self.login("vm")
        r = self.client.get(reverse("tickets:ticket_detail", args=[self.t1.pk]))
        self.assertContains(r, "Public reply")
        self.assertNotContains(r, "Confidential internal remark")

    def test_requester_permissions_on_actions(self):
        self.login("r1")
        t = self.t1
        self.assertEqual(self.client.get(reverse("tickets:ticket_edit", args=[t.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("tickets:ticket_assign", args=[t.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("tickets:ticket_take", args=[t.pk])).status_code, 403)
        # cannot move to a working status (invalid choice) but can resolve own ticket
        self.client.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "in_progress"})
        t.refresh_from_db()
        self.assertEqual(t.status, S.NEW)
        self.client.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "resolved", "resolution": "Fixed itself"})
        t.refresh_from_db()
        self.assertEqual(t.status, S.RESOLVED)
        # reopen requires a reason
        self.client.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "reopened", "reason": ""})
        t.refresh_from_db()
        self.assertEqual(t.status, S.RESOLVED)
        self.client.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "reopened", "reason": "It happened again"})
        t.refresh_from_db()
        self.assertEqual(t.status, S.REOPENED)

    def test_requester_cannot_post_internal_note(self):
        self.login("r1")
        self.client.post(reverse("tickets:ticket_comment", args=[self.t1.pk]), {"body": "trying", "is_internal": "on"})
        c = TicketComment.objects.get(body="trying")
        self.assertFalse(c.is_internal)  # field is not accepted for requesters

    def test_support_staff_work_tickets(self):
        self.login("sup")
        self.assertEqual(len(self.client.get(reverse("tickets:ticket_list")).context["tickets"]), 2)
        url = reverse("tickets:ticket_take", args=[self.t2.pk])
        self.client.post(url)
        self.t2.refresh_from_db()
        self.assertEqual((self.t2.assignee, self.t2.status), (self.sup, S.OPEN))
        self.client.post(url)  # already assigned
        self.assertEqual(self.t2.history.filter(field="assignee").count(), 1)
        self.client.post(reverse("tickets:ticket_status", args=[self.t2.pk]), {"status": "in_progress"})
        self.t2.refresh_from_db()
        self.assertEqual(self.t2.status, S.IN_PROGRESS)
        self.assertEqual(self.client.post(reverse("tickets:ticket_assign", args=[self.t2.pk]), {"assignee": self.tm.pk}).status_code, 403)
        # Support Staff may add categories (inline on the ticket form too) but not rename/deactivate them
        self.assertEqual(self.client.get(reverse("tickets:category_create")).status_code, 200)
        self.assertEqual(self.client.get(reverse("tickets:category_update", args=[cat().pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("tickets:category_list")).status_code, 200)
        self.client.post(reverse("tickets:ticket_comment", args=[self.t2.pk]), {"body": "note", "is_internal": "on"})
        self.assertTrue(TicketComment.objects.get(body="note").is_internal)

    def test_ticket_manager_assigns_staff_and_vendor(self):
        v = Vendor.objects.create(name="Acme", status="active")
        self.login("tm")
        r = self.client.post(reverse("tickets:ticket_assign", args=[self.t2.pk]), {"assignee": self.sup.pk, "vendor": v.pk})
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[self.t2.pk]))
        self.t2.refresh_from_db()
        self.assertEqual((self.t2.assignee, self.t2.vendor), (self.sup, v))
        # a requester cannot be chosen (invalid choice) and nothing changes
        self.client.post(reverse("tickets:ticket_assign", args=[self.t2.pk]), {"assignee": self.r1.pk, "vendor": v.pk})
        self.t2.refresh_from_db()
        self.assertEqual(self.t2.assignee, self.sup)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.t2.pk]))
        self.assertContains(page, "Save assignment")
        self.assertIn("assign_form", page.context)

    def test_auditor_and_vendor_manager_are_read_only(self):
        for name in ["aud", "vm"]:
            self.login(name)
            self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[self.t1.pk])).status_code, 200)
            self.assertEqual(self.client.get(reverse("tickets:ticket_create")).status_code, 403)
            self.assertEqual(self.client.get(reverse("tickets:ticket_edit", args=[self.t1.pk])).status_code, 403)
            for action in ["ticket_assign", "ticket_take", "ticket_comment"]:
                self.assertEqual(self.client.post(reverse(f"tickets:{action}", args=[self.t1.pk]), {"body": "x"}).status_code, 403, (name, action))
            r = self.client.post(reverse("tickets:ticket_status", args=[self.t1.pk]), {"status": "closed", "resolution": "x"})
            self.assertEqual(r.status_code, 403)
            self.t1.refresh_from_db()
            self.assertEqual(self.t1.status, S.NEW)

    def test_post_endpoints_reject_get(self):
        self.login("tm")
        for action in ["ticket_assign", "ticket_take", "ticket_status", "ticket_comment"]:
            self.assertEqual(self.client.get(reverse(f"tickets:{action}", args=[self.t1.pk])).status_code, 405, action)

    def test_sidebar_entries(self):
        self.login("aud")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn(reverse("tickets:ticket_list"), html)
        self.assertNotIn(reverse("tickets:ticket_create"), html)
        self.assertIn(reverse("tickets:category_list"), html)
        self.login("r1")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn(reverse("tickets:ticket_create"), html)
        self.assertIn("scope=mine", html)
        self.assertNotIn(reverse("tickets:category_list"), html)

    def test_detail_buttons_follow_state_and_permissions(self):
        self.login("sup")
        r = self.client.get(reverse("tickets:ticket_detail", args=[self.t1.pk]))
        self.assertTrue(r.context["can_take"])
        self.assertTrue(r.context["can_edit"])
        services.change_status(ticket=self.t1, actor=self.sup, new_status=S.CLOSED, resolution="x")
        r = self.client.get(reverse("tickets:ticket_detail", args=[self.t1.pk]))
        self.assertFalse(r.context["can_edit"])
        self.assertNotIn("comment_form", r.context)
        self.assertContains(r, "This ticket is closed")

    def test_closed_ticket_edit_is_blocked(self):
        services.change_status(ticket=self.t1, actor=self.sup, new_status=S.CLOSED, resolution="x")
        self.login("sup")
        r = self.client.get(reverse("tickets:ticket_edit", args=[self.t1.pk]))
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[self.t1.pk]))


# ------------------------------------------------------------------ views: create / edit
class CreateEditViewTests(MediaTestCase):
    def setUp(self):
        self.req, self.sup = make_user("req", "Requester"), make_user("sup", "Support Staff")

    def payload(self, **over):
        data = {"title": "Cannot print invoices", "description": "Error 500 when printing", "category": cat().pk,
                "subcategory": sub().pk}
        data.update(over)
        return data

    def test_requester_creates_ticket(self):
        self.client.login(username="req", password=PW)
        page = self.client.get(reverse("tickets:ticket_create"))
        self.assertNotContains(page, 'name="priority"')
        self.assertNotContains(page, 'name="requester"')
        self.assertContains(page, "data-parent=")  # subcategory options carry their parent for the JS filter
        r = self.client.post(reverse("tickets:ticket_create"), self.payload(priority="critical"))  # priority ignored
        t = Ticket.objects.get()
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertEqual((t.requester, t.created_by, t.priority, t.status), (self.req, self.req, "medium", S.NEW))
        self.assertTrue(t.number.startswith("TKT-"))

    def test_staff_creates_for_someone_else_with_priority(self):
        self.client.login(username="sup", password=PW)
        self.client.post(reverse("tickets:ticket_create"), self.payload(requester=self.req.pk, priority="high"))
        t = Ticket.objects.get()
        self.assertEqual((t.requester, t.created_by, t.priority), (self.req, self.sup, "high"))

    def test_requester_cannot_impersonate_via_post(self):
        other = make_user("other", "Requester")
        self.client.login(username="req", password=PW)
        self.client.post(reverse("tickets:ticket_create"), self.payload(requester=other.pk))
        self.assertEqual(Ticket.objects.get().requester, self.req)

    def test_validation(self):
        self.client.login(username="req", password=PW)
        url = reverse("tickets:ticket_create")
        r = self.client.post(url, self.payload(subcategory=sub("Delivery delay").pk))
        self.assertContains(r, "does not belong to the selected category")
        self.assertEqual(self.client.post(url, self.payload(title="  ")).status_code, 200)
        self.assertEqual(self.client.post(url, self.payload(description="")).status_code, 200)
        self.assertEqual(self.client.post(url, self.payload(category="9999")).status_code, 200)
        self.assertEqual(Ticket.objects.count(), 0)

    def test_inactive_categories_not_offered(self):
        c = Category.objects.get(name="Hardware")
        c.is_active = False
        c.save()
        s = sub()
        s.is_active = False
        s.save()
        self.client.login(username="req", password=PW)
        form = self.client.get(reverse("tickets:ticket_create")).context["form"]
        self.assertNotIn(c, form.fields["category"].queryset)
        self.assertNotIn(s, form.fields["subcategory"].queryset)
        r = self.client.post(reverse("tickets:ticket_create"), self.payload(category=c.pk, subcategory=""))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Ticket.objects.count(), 0)

    def test_attachment_on_create_and_rejection(self):
        self.client.login(username="req", password=PW)
        self.client.post(reverse("tickets:ticket_create"), {**self.payload(), "file": pdf("screenshot.pdf")})
        t = Ticket.objects.get()
        a = t.attachments.get()
        self.assertEqual((a.original_name, a.size, a.uploaded_by, a.comment), ("screenshot.pdf", len(PDF), self.req, None))
        self.assertTrue(a.file.name.startswith(f"ticket_attachments/{t.pk}/"))
        self.assertNotIn("screenshot", a.file.name)
        self.assertEqual(logs(action="create", object_id=str(t.pk)).get().changes["attachment"], [None, "screenshot.pdf"])
        bad = self.client.post(reverse("tickets:ticket_create"), {**self.payload(title="Second"), "file": pdf("virus.exe", b"MZ")})
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(Ticket.objects.count(), 1)

    def test_edit_by_staff_records_history_and_audit(self):
        t = new_ticket(self.req)
        self.client.login(username="sup", password=PW)
        r = self.client.post(reverse("tickets:ticket_edit", args=[t.pk]),
                             {"title": "Better title", "description": t.description, "category": t.category_id,
                              "subcategory": sub().pk, "priority": "high"})
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[t.pk]))
        t.refresh_from_db()
        self.assertEqual((t.title, t.priority, t.subcategory), ("Better title", "high", sub()))
        self.assertEqual({h.field for h in t.history.exclude(field="status")}, {"title", "priority", "subcategory"})
        self.assertEqual(logs(action="update", object_id=str(t.pk)).get().changes["priority"], ["Medium", "High"])

    def test_edit_form_keeps_current_inactive_category(self):
        t = new_ticket(self.req)
        Category.objects.filter(pk=t.category_id).update(is_active=False)
        self.client.login(username="sup", password=PW)
        form = self.client.get(reverse("tickets:ticket_edit", args=[t.pk])).context["form"]
        self.assertIn(t.category, form.fields["category"].queryset)

    def test_failed_audit_rolls_back_creation(self):
        self.client.login(username="req", password=PW)
        self.client.raise_request_exception = False
        with mock.patch("apps.tickets.services.log_action", side_effect=RuntimeError("boom")):
            r = self.client.post(reverse("tickets:ticket_create"), self.payload())
        self.assertEqual(r.status_code, 500)
        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(TicketCounter.objects.filter(last_number__gt=0).count(), 0)  # number not consumed


# ------------------------------------------------------------------ views: list
class ListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.req, cls.other = make_user("req", "Requester"), make_user("other", "Requester")
        cls.sup, cls.tm = make_user("sup", "Support Staff"), make_user("tm", "Ticket Manager")
        cls.vendor = Vendor.objects.create(name="Acme", status="active")
        cls.t_low = new_ticket(cls.req, title="Low one", priority="low", actor=cls.sup)
        cls.t_crit = new_ticket(cls.req, title="Critical outage", priority="critical", actor=cls.sup, category=cat("Network"))
        cls.t_med = new_ticket(cls.other, title="Medium thing", actor=cls.sup)
        cls.t_high = new_ticket(cls.other, title="High priority", priority="high", actor=cls.sup)
        services.assign_ticket(ticket=cls.t_crit, actor=cls.tm, assignee=cls.sup, vendor=cls.vendor)
        services.change_status(ticket=cls.t_high, actor=cls.sup, new_status=S.CLOSED, resolution="done")
        for i in range(22):
            new_ticket(cls.other, title=f"Bulk {i:02d}", actor=cls.sup)

    def setUp(self):
        self.client.login(username="tm", password=PW)

    def titles(self, **params):
        r = self.client.get(reverse("tickets:ticket_list"), params)
        self.assertEqual(r.status_code, 200)
        return [t.title for t in r.context["tickets"]]

    def test_pagination(self):
        r = self.client.get(reverse("tickets:ticket_list"))
        self.assertEqual((len(r.context["tickets"]), r.context["paginator"].count), (20, 26))
        self.assertEqual(len(self.client.get(reverse("tickets:ticket_list"), {"page": 2}).context["tickets"]), 6)

    def test_filters(self):
        self.assertEqual(self.titles(q="outage"), ["Critical outage"])
        self.assertEqual(self.titles(q=self.t_med.number), ["Medium thing"])
        self.assertEqual(self.titles(q="req", priority="low"), ["Low one"])
        self.assertEqual(self.titles(status="closed"), ["High priority"])
        self.assertEqual(self.titles(status="open"), ["Critical outage"])
        self.assertNotIn("High priority", self.titles(status="active", page=1))
        self.assertEqual(self.titles(category=cat("Network").pk), ["Critical outage"])
        self.assertEqual(self.titles(vendor=self.vendor.pk), ["Critical outage"])
        self.assertEqual(self.titles(assignee=self.sup.pk), ["Critical outage"])
        self.assertEqual(len(self.titles(assignee="none", page=1)), 20)
        self.client.login(username="sup", password=PW)
        self.assertEqual(self.titles(assignee="me"), ["Critical outage"])

    def test_scopes(self):
        self.client.login(username="sup", password=PW)
        self.assertEqual(self.titles(scope="assigned"), ["Critical outage"])
        self.assertEqual(len(self.titles(scope="mine", page=1)), 20)  # sup created all of them
        self.assertNotIn("Critical outage", self.titles(scope="unassigned", page=1))
        self.assertNotIn("High priority", [t for p in (1, 2) for t in self.titles(scope="open", page=p)])
        self.client.login(username="req", password=PW)
        self.assertEqual(set(self.titles(scope="mine")), {"Low one", "Critical outage"})
        self.assertEqual(self.client.get(reverse("tickets:ticket_list"), {"scope": "bogus"}).context["scope"], "")

    def test_sorting(self):
        order = self.titles(sort="priority", q="priority")  # only High priority
        self.assertEqual(order, ["High priority"])
        r = self.client.get(reverse("tickets:ticket_list"), {"sort": "priority"})
        ranks = [t.priority_rank for t in r.context["tickets"]]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual(r.context["tickets"][0].title, "Critical outage")
        r = self.client.get(reverse("tickets:ticket_list"), {"sort": "-priority"})
        ranks = [t.priority_rank for t in r.context["tickets"]]
        self.assertEqual(ranks, sorted(ranks, reverse=True))
        r = self.client.get(reverse("tickets:ticket_list"), {"sort": "number"})
        numbers = [t.number for t in r.context["tickets"]]
        self.assertEqual(numbers, sorted(numbers))
        self.assertEqual(self.client.get(reverse("tickets:ticket_list"), {"sort": "x; drop table"}).context["sort"], "-created")

    def test_bad_filter_values_do_not_crash(self):
        r = self.client.get(reverse("tickets:ticket_list"), {"status": "bogus", "priority": "x", "category": "abc", "assignee": "zz"})
        self.assertEqual(r.status_code, 200)

    def test_empty_state(self):
        self.assertContains(self.client.get(reverse("tickets:ticket_list"), {"q": "zzz-none"}), "No tickets match your filters")


# ------------------------------------------------------------------ attachments
class AttachmentTests(MediaTestCase):
    def setUp(self):
        self.req, self.sup, self.other = make_user("req", "Requester"), make_user("sup", "Support Staff"), make_user("other", "Requester")
        self.t = new_ticket(self.req)
        self.client.login(username="sup", password=PW)
        self.client.post(reverse("tickets:ticket_comment", args=[self.t.pk]), {"body": "Public file", "file": pdf("public.pdf")})
        self.client.post(reverse("tickets:ticket_comment", args=[self.t.pk]),
                         {"body": "Private file", "is_internal": "on", "file": pdf("private.pdf")})
        self.public = TicketAttachment.objects.get(original_name="public.pdf")
        self.private = TicketAttachment.objects.get(original_name="private.pdf")

    def url(self, a):
        return reverse("tickets:attachment_download", args=[a.pk])

    def test_attachments_stored_and_linked_to_comments(self):
        self.assertEqual(self.public.comment.body, "Public file")
        self.assertTrue(self.private.comment.is_internal)
        self.assertEqual(logs(action="comment", object_id=str(self.t.pk)).count(), 2)

    def test_requester_downloads_public_but_not_internal(self):
        self.client.login(username="req", password=PW)
        r = self.client.get(self.url(self.public), REMOTE_ADDR="192.0.2.9")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(b"".join(r.streaming_content), PDF)
        self.assertIn("attachment", r["Content-Disposition"])
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r["Content-Type"], "application/pdf")
        log = logs(action=AuditAction.DOWNLOAD, object_id=str(self.t.pk)).get()
        self.assertEqual((log.actor, log.ip_address, log.changes["file"][1]), (self.req, "192.0.2.9", "public.pdf"))
        self.assertEqual(self.client.get(self.url(self.private)).status_code, 404)
        detail = self.client.get(reverse("tickets:ticket_detail", args=[self.t.pk]))
        self.assertContains(detail, "public.pdf")
        self.assertNotContains(detail, "private.pdf")

    def test_other_requester_and_anonymous_blocked(self):
        self.client.login(username="other", password=PW)
        self.assertEqual(self.client.get(self.url(self.public)).status_code, 404)
        anon = self.client_class()
        self.assertEqual(anon.get(self.url(self.public)).status_code, 302)

    def test_staff_and_auditor_download_internal(self):
        for name in ["sup", "aud"]:
            if name == "aud":
                make_user("aud", "Auditor")
            self.client.login(username=name, password=PW)
            self.assertEqual(self.client.get(self.url(self.private)).status_code, 200)

    def test_vendor_manager_cannot_download_internal(self):
        make_user("vm", "Vendor Manager")
        self.client.login(username="vm", password=PW)
        self.assertEqual(self.client.get(self.url(self.public)).status_code, 200)
        self.assertEqual(self.client.get(self.url(self.private)).status_code, 404)

    def test_no_public_url_and_missing_file(self):
        for url in (f"/media/{self.public.file.name}", f"/{self.public.file.name}"):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.public.file.storage.delete(self.public.file.name)
        before = logs(action="download").count()
        self.assertEqual(self.client.get(self.url(self.public)).status_code, 404)
        self.assertEqual(logs(action="download").count(), before)

    def test_invalid_comment_upload_rejected(self):
        before = self.t.comments.count()
        r = self.client.post(reverse("tickets:ticket_comment", args=[self.t.pk]), {"body": "x", "file": pdf("a.exe", b"MZ")}, follow=True)
        self.assertEqual(self.t.comments.count(), before)
        self.assertContains(r, "not allowed")


# ------------------------------------------------------------------ categories (views)
class CategoryViewTests(TestCase):
    def setUp(self):
        make_user("tm", "Ticket Manager")
        self.client.login(username="tm", password=PW)

    def test_create_top_level_and_subcategory_audited(self):
        r = self.client.post(reverse("tickets:category_create"), {"name": "Facilities", "is_active": "on"})
        self.assertRedirects(r, reverse("tickets:category_list"))
        c = Category.objects.get(name="Facilities")
        self.assertEqual(logs(action="create", object_id=str(c.pk)).count(), 1)
        page = self.client.get(reverse("tickets:category_create"), {"parent": c.pk})
        self.assertEqual(page.context["form"].initial["parent"], c.pk)
        self.client.post(reverse("tickets:category_create"), {"name": "Lifts", "parent": c.pk, "is_active": "on"})
        self.assertEqual(Category.objects.get(name="Lifts").parent, c)

    def test_validation(self):
        r = self.client.post(reverse("tickets:category_create"), {"name": "software issue", "is_active": "on"})
        self.assertContains(r, "already exists")
        r = self.client.post(reverse("tickets:category_create"), {"name": "Deep", "parent": sub().pk, "is_active": "on"})
        self.assertEqual(r.status_code, 200)  # parent must be top-level (not offered / invalid choice)
        self.assertFalse(Category.objects.filter(name="Deep").exists())
        r = self.client.post(reverse("tickets:category_create"), {"name": "Bug / error", "parent": cat().pk, "is_active": "on"})
        self.assertContains(r, "already has a subcategory")

    def test_update_and_toggle(self):
        c = cat("Hardware")
        self.client.post(reverse("tickets:category_update", args=[c.pk]), {"name": "Hardware & devices", "is_active": "on"})
        c.refresh_from_db()
        self.assertEqual(c.name, "Hardware & devices")
        self.assertEqual(logs(action="update", object_id=str(c.pk)).get().changes["name"], ["Hardware", "Hardware & devices"])
        self.client.post(reverse("tickets:category_toggle_active", args=[c.pk]))
        c.refresh_from_db()
        self.assertFalse(c.is_active)
        self.assertEqual(logs(action="deactivate", object_id=str(c.pk)).count(), 1)
        self.assertEqual(self.client.get(reverse("tickets:category_toggle_active", args=[c.pk])).status_code, 405)

    def test_category_with_children_cannot_become_subcategory(self):
        r = self.client.post(reverse("tickets:category_update", args=[cat().pk]),
                             {"name": "Software issue", "parent": cat("Hardware").pk, "is_active": "on"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(Category.objects.get(name="Software issue", parent__isnull=True).parent)

    def test_list_shows_hierarchy(self):
        r = self.client.get(reverse("tickets:category_list"))
        self.assertContains(r, "Software issue")
        self.assertContains(r, "Bug / error")


# ------------------------------------------------------------------ vendor card & admin
class IntegrationTests(TestCase):
    def test_vendor_page_shows_ticket_statistics_to_permitted_roles(self):
        v = Vendor.objects.create(name="Acme", status="active")
        tm, req = make_user("tm", "Ticket Manager"), make_user("req", "Requester")
        t = new_ticket(req)
        services.assign_ticket(ticket=t, actor=tm, assignee=tm, vendor=v)
        for role_user in ("tm", "aud", "vm", "sup"):
            if role_user != "tm":
                make_user(role_user, {"aud": "Auditor", "vm": "Vendor Manager", "sup": "Support Staff"}[role_user])
            self.client.login(username=role_user, password=PW)
            r = self.client.get(reverse("vendors:vendor_detail", args=[v.pk]))
            self.assertContains(r, "Tickets for this vendor", msg_prefix=role_user)
        self.client.login(username="tm", password=PW)
        self.assertContains(self.client.get(reverse("vendors:vendor_detail", args=[v.pk])), f"?vendor={v.pk}")
        empty = Vendor.objects.create(name="Idle", status="active")
        self.assertContains(self.client.get(reverse("vendors:vendor_detail", args=[empty.pk])), "No tickets assigned to this vendor yet")

    def test_admin_site_is_view_only_for_tickets(self):
        User.objects.create_superuser("root", "root@example.test", PW)
        self.client.login(username="root", password=PW)
        self.assertEqual(self.client.get(reverse("admin:tickets_ticket_changelist")).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:tickets_ticket_add")).status_code, 403)
        t = new_ticket(make_user("req", "Requester"))
        self.assertEqual(self.client.post(reverse("admin:tickets_ticket_delete", args=[t.pk]), {"post": "yes"}).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:tickets_category_changelist")).status_code, 200)

    def test_new_audit_actions_available_in_filter(self):
        from apps.audit_logs.forms import AuditLogFilterForm
        values = {v for v, _ in AuditLogFilterForm().fields["action"].choices}
        self.assertTrue({"assign", "status_change", "reopen", "comment"} <= values)

    def test_all_ticket_pages_render(self):
        tm, req = make_user("tm", "Ticket Manager"), make_user("req", "Requester")
        t = new_ticket(req, subcategory=sub())
        services.add_comment(ticket=t, author=tm, body="hello", is_internal=True)
        self.client.login(username="tm", password=PW)
        for url in [reverse("tickets:ticket_list"), reverse("tickets:ticket_create"), reverse("tickets:ticket_detail", args=[t.pk]),
                    reverse("tickets:ticket_edit", args=[t.pk]), reverse("tickets:category_list"), reverse("tickets:category_create"),
                    reverse("tickets:category_update", args=[cat().pk]), reverse("tickets:ticket_list") + "?scope=mine"]:
            self.assertEqual(self.client.get(url).status_code, 200, url)
