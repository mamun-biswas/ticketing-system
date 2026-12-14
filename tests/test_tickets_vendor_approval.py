"""Vendor users can raise tickets; organisation staff (System Administrator, Ticket Manager) must approve them.

Awaiting approval: no SLA, no assignment or status moves, approvers notified, comments allowed.
Approve: status New (normal queue), priority set by the approver, SLA starts at approval, assigners notified.
Reject: reason required, posted as a public reply, status Rejected (final, read-only), vendor notified.
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import AuditLog
from apps.dashboard import services as dash
from apps.notifications.models import Notification
from apps.sla.models import TicketSLA
from apps.tickets import services
from apps.tickets.models import Category, Ticket, TicketComment
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
S = Ticket.Status
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


class ApprovalBase(TestCase):
    def setUp(self):
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.other = Vendor.objects.create(name="Other Co", status="active")
        self.va = make_user("va", "Vendor User", vendor=self.acme)
        self.va2 = make_user("va2", "Vendor User", vendor=self.acme)
        self.vo = make_user("vo", "Vendor User", vendor=self.other)
        self.admin = make_user("admin", "System Administrator")
        self.tm = make_user("tm", "Ticket Manager")
        self.sup = make_user("sup", "Support Staff")
        self.req = make_user("req", "Requester")
        self.category = Category.objects.filter(parent__isnull=True).first()

    def login(self, user):
        self.client.login(username=user.username, password=PW)

    def raise_ticket(self, user=None, **extra):
        self.login(user or self.va)
        data = {"title": "Meter sync fails", "description": "Since the last update", "category": self.category.pk,
                "subcategory": ""}
        data.update(extra)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(reverse("tickets:ticket_create"), data)
        return r, Ticket.objects.order_by("-pk").first()

    def fresh(self, ticket):
        return Ticket.objects.get(pk=ticket.pk)


class VendorRaisesTicketTests(ApprovalBase):
    def test_form_explains_approval_and_hides_staff_fields(self):
        self.login(self.va)
        r = self.client.get(reverse("tickets:ticket_create"))
        self.assertContains(r, "Your ticket needs approval.")
        form = r.context["form"]
        for hidden in ("priority", "requester", "new_category"):
            self.assertNotIn(hidden, form.fields)
        self.assertIn("file", form.fields)

    def test_ticket_waits_for_approval(self):
        r, t = self.raise_ticket(file=[SimpleUploadedFile("log.pdf", PDF)])
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertEqual((t.status, t.requester, t.created_by, t.vendor, t.requires_approval, t.priority),
                         (S.APPROVAL, self.va, self.va, self.acme, True, "medium"))
        self.assertEqual(t.attachments.count(), 1)
        self.assertFalse(TicketSLA.objects.filter(ticket=t).exists())  # no SLA clock while waiting
        self.assertEqual(t.history.get(field="status").new_value, "Awaiting approval")
        audit = AuditLog.objects.get(action="create", object_id=str(t.pk), content_type__model="ticket")
        self.assertEqual(audit.changes["status"], [None, "Awaiting approval"])
        page = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertContains(page, "Awaiting approval")
        self.assertContains(page, "reviews it before work starts")
        self.assertNotContains(page, reverse("tickets:ticket_approve", args=[t.pk]))

    def test_approvers_notified_not_assigners_yet(self):
        _, t = self.raise_ticket()
        got = set(Notification.objects.filter(object_id=str(t.pk)).values_list("recipient__username", "event_type"))
        self.assertIn(("admin", "ticket_approval"), got)
        self.assertIn(("tm", "ticket_approval"), got)
        self.assertNotIn("sup", {u for u, _ in got})
        self.assertFalse(Notification.objects.filter(event_type="ticket_created").exists())

    def test_visibility(self):
        _, t = self.raise_ticket()
        for user, code in ((self.va2, 200), (self.vo, 404), (self.req, 404), (self.tm, 200), (self.sup, 200)):
            self.login(user)
            self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[t.pk])).status_code, code,
                             user.username)

    def test_my_tickets_for_vendor_user(self):
        _, t = self.raise_ticket()
        r = self.client.get(reverse("tickets:ticket_list"), {"scope": "mine"})
        self.assertEqual([x.pk for x in r.context["tickets"]], [t.pk])

    def test_nothing_else_happens_while_waiting(self):
        _, t = self.raise_ticket()
        with self.assertRaisesMessage(ValidationError, "awaiting approval"):
            services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        self.assertEqual(services.allowed_status_choices(self.tm, t), [])
        with self.assertRaises(ValidationError):
            services.change_status(ticket=t, actor=self.tm, new_status=S.OPEN)
        self.login(self.tm)
        page = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertIsNone(page.context.get("assign_form"))
        self.assertFalse(page.context["can_take"])
        self.assertIsNone(page.context["status_form"])

    def test_clarifying_comments_reach_approvers(self):
        _, t = self.raise_ticket()
        Notification.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            services.add_comment(ticket=t, author=self.va, body="Screenshot follows")
        self.assertTrue(Notification.objects.filter(recipient=self.tm, event_type="ticket_comment").exists())


class ApproveTests(ApprovalBase):
    def test_approve_from_ticket_page(self):
        _, t = self.raise_ticket()
        self.login(self.tm)
        page = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertContains(page, reverse("tickets:ticket_approve", args=[t.pk]))
        Notification.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(reverse("tickets:ticket_approve", args=[t.pk]), {"priority": "high"}, follow=True)
        self.assertContains(r, "was approved")
        t = self.fresh(t)
        self.assertEqual((t.status, t.priority, t.reviewed_by), (S.NEW, "high", self.tm))
        self.assertTrue(t.requires_approval)
        self.assertEqual(AuditLog.objects.filter(action="approve", object_id=str(t.pk)).get().changes,
                         {"status": ["Awaiting approval", "New"], "priority": ["Medium", "High"]})
        events = set(Notification.objects.values_list("recipient__username", "event_type"))
        self.assertIn(("va", "ticket_approved"), events)
        self.assertIn(("admin", "ticket_created"), events)  # now it needs assignment
        self.assertContains(r, "Approved")  # side panel shows who approved

    def test_sla_starts_at_approval_not_at_creation(self):
        _, t = self.raise_ticket()
        later = timezone.now() + timedelta(hours=5)
        with mock.patch("django.utils.timezone.now", return_value=later):
            services.approve_ticket(ticket=t, actor=self.tm)
        sla = TicketSLA.objects.get(ticket=t)
        self.assertEqual(sla.start_at, later)

    def test_after_approval_normal_workflow(self):
        _, t = self.raise_ticket()
        services.approve_ticket(ticket=t, actor=self.admin)
        services.assign_ticket(ticket=self.fresh(t), actor=self.tm, assignee=self.va, vendor=None)
        self.assertEqual(self.fresh(t).status, S.OPEN)

    def test_who_may_approve(self):
        _, t = self.raise_ticket()
        for user in (self.sup, self.req, self.va):
            with self.assertRaises(PermissionDenied):
                services.approve_ticket(ticket=t, actor=user)
            self.login(user)
            self.assertIn(self.client.post(reverse("tickets:ticket_approve", args=[t.pk]), {"priority": "low"}).status_code,
                          (403, 404))
        self.va.user_permissions.add(*Group.objects.get(name="Ticket Manager").permissions.all())
        with self.assertRaises(PermissionDenied):  # a vendor user never approves, whatever permissions they hold
            services.approve_ticket(ticket=t, actor=User.objects.get(pk=self.va.pk))
        self.assertEqual(self.fresh(t).status, S.APPROVAL)

    def test_cannot_approve_twice_or_non_vendor_tickets(self):
        _, t = self.raise_ticket()
        services.approve_ticket(ticket=t, actor=self.tm)
        with self.assertRaisesMessage(ValidationError, "not awaiting approval"):
            services.approve_ticket(ticket=self.fresh(t), actor=self.tm)
        staff_ticket = services.create_ticket(actor=self.req, requester=self.req, title="x", description="y",
                                              category=self.category)
        self.assertEqual(staff_ticket.status, S.NEW)
        self.assertFalse(staff_ticket.requires_approval)
        with self.assertRaises(ValidationError):
            services.approve_ticket(ticket=staff_ticket, actor=self.tm)


class RejectTests(ApprovalBase):
    def test_reject_with_reason(self):
        _, t = self.raise_ticket()
        self.login(self.admin)
        Notification.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(reverse("tickets:ticket_reject", args=[t.pk]),
                                 {"reason": "Duplicate of TKT-2026-000010"}, follow=True)
        self.assertContains(r, "was not approved")
        t = self.fresh(t)
        self.assertEqual((t.status, t.reviewed_by), (S.REJECTED, self.admin))
        reply = TicketComment.objects.get(ticket=t)
        self.assertEqual((reply.body, reply.is_internal), ("Not approved: Duplicate of TKT-2026-000010", False))
        self.assertTrue(AuditLog.objects.filter(action="reject", object_id=str(t.pk)).exists())
        note = Notification.objects.get(recipient=self.va, event_type="ticket_rejected")
        self.assertNotIn("Duplicate", note.message)  # no free text in notifications
        self.assertFalse(TicketSLA.objects.filter(ticket=t).exists())
        self.login(self.va)
        page = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertContains(page, "Not approved")
        self.assertContains(page, "Duplicate of TKT-2026-000010")
        self.assertIsNone(page.context.get("comment_form"))

    def test_reason_required(self):
        _, t = self.raise_ticket()
        with self.assertRaises(ValidationError):
            services.reject_ticket(ticket=t, actor=self.tm, reason="  no ")
        self.login(self.tm)
        r = self.client.post(reverse("tickets:ticket_reject", args=[t.pk]), {"reason": ""}, follow=True)
        self.assertEqual(self.fresh(t).status, S.APPROVAL)
        self.assertContains(r, "required")

    def test_rejected_ticket_is_read_only(self):
        _, t = self.raise_ticket()
        services.reject_ticket(ticket=t, actor=self.tm, reason="Out of scope")
        t = self.fresh(t)
        for action in (lambda: services.add_comment(ticket=t, author=self.va, body="but…"),
                       lambda: services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme),
                       lambda: services.change_status(ticket=t, actor=self.tm, new_status=S.REOPENED, reason="x"),
                       lambda: services.approve_ticket(ticket=t, actor=self.tm)):
            with self.assertRaises(ValidationError):
                action()
        with self.assertRaisesMessage(ValidationError, "not approved and is read-only"):
            services.update_ticket_details(ticket=t, actor=self.tm, title="x", description="y",
                                           category=self.category, subcategory=None, priority="low")


class ApproverScreensTests(ApprovalBase):
    def test_list_scope_and_dashboard_tile_for_approvers_only(self):
        _, t = self.raise_ticket()
        self.login(self.tm)
        r = self.client.get(reverse("tickets:ticket_list"), {"scope": "approval"})
        self.assertEqual(r.context["scope"], "approval")
        self.assertEqual([x.pk for x in r.context["tickets"]], [t.pk])
        self.assertEqual(dash.dashboard(self.tm)["awaiting_approval"], 1)
        home = self.client.get(reverse("dashboard:home"))
        self.assertContains(home, "Awaiting approval")
        self.assertNotIn("awaiting_approval", dash.dashboard(self.sup))
        self.login(self.sup)
        self.assertNotIn("approval", [k for k, _, _ in self.client.get(reverse("tickets:ticket_list")).context["scope_links"]])

    def test_pipeline_and_badges_include_new_statuses_when_used(self):
        _, t = self.raise_ticket()
        _, t2 = self.raise_ticket()
        services.reject_ticket(ticket=t2, actor=self.tm, reason="Not needed")
        pipe = {s["value"]: s["count"] for s in dash.dashboard(self.tm)["pipeline"]}
        self.assertEqual((pipe["approval"], pipe["rejected"]), (1, 1))
        self.login(self.tm)
        r = self.client.get(reverse("tickets:ticket_list"), {"status": "approval"})
        self.assertEqual([x.pk for x in r.context["tickets"]], [t.pk])
        self.assertContains(r, "tv-badge-warning")

    def test_reports_still_build(self):
        from apps.reports import services as reports
        from apps.reports.services import ReportFilters

        self.raise_ticket()
        for builder in (reports.ticket_report, reports.employee_report):
            builder(self.admin, ReportFilters())

    def test_migration_roles(self):
        perms = lambda role: set(Group.objects.get(name=role).permissions.values_list("codename", flat=True))  # noqa: E731
        self.assertIn("approve_ticket", perms("System Administrator"))
        self.assertIn("approve_ticket", perms("Ticket Manager"))
        self.assertNotIn("approve_ticket", perms("Support Staff"))
        self.assertIn("add_ticket", perms("Vendor User"))
        self.assertNotIn("approve_ticket", perms("Vendor User"))
