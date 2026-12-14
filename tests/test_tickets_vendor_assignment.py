"""Tickets: organisation staff (with the assign permission) can assign a ticket to an internal user OR a vendor user.

Rules (apps/tickets/services.py):
* assignable = internal users with `change_ticket` + vendor users of an ACTIVE vendor with `change_ticket_status`;
* assigning a vendor user puts the ticket under that user's vendor (filled in when no vendor is chosen); a different
  vendor is refused, so the assignee can always see the ticket;
* the dropdown shows the vendor's name only for vendor users, grouped per vendor.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.audit_logs.models import AuditLog
from apps.notifications.models import Notification
from apps.tickets import services
from apps.tickets.forms import AssignForm, TicketFilterForm
from apps.tickets.models import Category, Ticket, TicketHistory
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
S = Ticket.Status


def make_user(username, role=None, first="", last="", **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW,
                                    first_name=first, last_name=last, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def new_ticket(requester, title="Printer offline"):
    category = Category.objects.filter(parent__isnull=True).first()
    return services.create_ticket(actor=requester, requester=requester, title=title, description="Details",
                                  category=category)


class VendorAssignmentBase(TestCase):
    def setUp(self):
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.beta = Vendor.objects.create(name="Beta Networks", status="active")
        self.tm = make_user("tm", "Ticket Manager", "Tania", "Manager")
        self.sup = make_user("sup", "Support Staff", "Sami", "Support")
        self.req = make_user("req", "Requester", "Rina", "Requester")
        self.va = make_user("va", "Vendor User", "Vikram", "Acme", vendor=self.acme)
        self.vb = make_user("vb", "Vendor User", "Bela", "Beta", vendor=self.beta)
        self.ticket = new_ticket(self.req)

    def fresh(self):
        return Ticket.objects.select_related("assignee", "vendor").get(pk=self.ticket.pk)

    def login(self, user):
        self.client.login(username=user.username, password=PW)


class AssignableUsersTests(VendorAssignmentBase):
    def names(self, actor=None):
        return set(services.assignable_users(actor or self.tm).values_list("username", flat=True))

    def test_internal_staff_and_vendor_users_are_assignable(self):
        self.assertEqual(self.names(), {"tm", "sup", "va", "vb"})  # requester cannot work tickets

    def test_inactive_vendor_or_user_or_role_without_progress_is_excluded(self):
        self.beta.status = "inactive"
        self.beta.save()
        self.va.is_active = False
        self.va.save()
        make_user("vnone", None, vendor=self.acme)  # vendor user without the Vendor User role
        self.assertEqual(self.names(), {"tm", "sup"})

    def test_label_shows_vendor_only_for_vendor_users(self):
        self.assertEqual(services.assignee_label(self.sup), "Sami Support (sup)")
        self.assertEqual(services.assignee_label(self.va), "Vikram Acme (va) · Acme Software")
        self.assertEqual(services.assignee_label(self.va, with_username=False), "Vikram Acme · Acme Software")


class AssignServiceTests(VendorAssignmentBase):
    def test_assign_vendor_user_fills_in_vendor_and_opens_ticket(self):
        services.assign_ticket(ticket=self.ticket, actor=self.tm, assignee=self.va, vendor=None)
        t = self.fresh()
        self.assertEqual((t.assignee, t.vendor, t.status), (self.va, self.acme, S.OPEN))
        fields = set(TicketHistory.objects.filter(ticket=t).values_list("field", flat=True))
        self.assertTrue({"assignee", "vendor", "status"} <= fields)
        changes = AuditLog.objects.filter(action="assign", object_id=str(t.pk)).latest("id").changes
        self.assertEqual(changes["assignee"], [None, "va"])
        self.assertEqual(changes["vendor"], [None, "Acme Software"])

    def test_assign_vendor_user_with_matching_vendor(self):
        services.assign_ticket(ticket=self.ticket, actor=self.tm, assignee=self.va, vendor=self.acme)
        self.assertEqual((self.fresh().assignee, self.fresh().vendor), (self.va, self.acme))

    def test_other_vendor_is_refused_and_nothing_changes(self):
        with self.assertRaisesMessage(ValidationError, "works for Acme Software"):
            services.assign_ticket(ticket=self.ticket, actor=self.tm, assignee=self.va, vendor=self.beta)
        t = self.fresh()
        self.assertEqual((t.assignee, t.vendor, t.status), (None, None, S.NEW))

    def test_vendor_cannot_be_removed_or_changed_under_a_vendor_assignee(self):
        services.assign_ticket(ticket=self.ticket, actor=self.tm, assignee=self.va, vendor=None)
        t = self.fresh()
        for vendor in (None, self.beta):
            with self.assertRaises(ValidationError):
                services.assign_ticket(ticket=t, actor=self.tm, assignee=self.va, vendor=vendor)
        self.assertEqual(self.fresh().vendor, self.acme)

    def test_switch_between_vendor_users_and_back_to_internal(self):
        services.assign_ticket(ticket=self.ticket, actor=self.tm, assignee=self.va, vendor=None)
        services.assign_ticket(ticket=self.fresh(), actor=self.tm, assignee=self.vb, vendor=self.beta)
        self.assertEqual((self.fresh().assignee, self.fresh().vendor), (self.vb, self.beta))
        services.assign_ticket(ticket=self.fresh(), actor=self.tm, assignee=self.sup, vendor=self.beta)
        self.assertEqual((self.fresh().assignee, self.fresh().vendor), (self.sup, self.beta))  # vendor kept
        services.assign_ticket(ticket=self.fresh(), actor=self.tm, assignee=self.sup, vendor=None)
        self.assertIsNone(self.fresh().vendor)

    def test_internal_assignment_unchanged(self):
        services.assign_ticket(ticket=self.ticket, actor=self.tm, assignee=self.sup, vendor=None)
        self.assertEqual((self.fresh().assignee, self.fresh().vendor), (self.sup, None))
        services.assign_ticket(ticket=self.fresh(), actor=self.tm, assignee=self.sup, vendor=self.beta)
        self.assertEqual(self.fresh().vendor, self.beta)

    def test_inactive_vendor_user_cannot_be_assigned(self):
        self.acme.status = "inactive"
        self.acme.save()
        with self.assertRaises(ValidationError):
            services.assign_ticket(ticket=self.ticket, actor=self.tm, assignee=User.objects.get(pk=self.va.pk),
                                   vendor=None)

    def test_closed_ticket_rule_still_applies(self):
        services.change_status(ticket=self.ticket, actor=self.tm, new_status=S.CLOSED, resolution="Duplicate")
        with self.assertRaises(ValidationError):
            services.assign_ticket(ticket=self.fresh(), actor=self.tm, assignee=self.va, vendor=None)


class AssignFormTests(VendorAssignmentBase):
    def form(self, data=None):
        return AssignForm(data, actor=self.tm, ticket=self.fresh())

    def test_dropdown_groups_internal_staff_and_each_vendor(self):
        choices = list(self.form().fields["assignee"].choices)
        self.assertEqual(choices[0], ("", "— Unassigned —"))
        groups = {label: opts for label, opts in choices[1:]}
        self.assertEqual(list(groups), ["Organisation staff", "Vendor: Acme Software", "Vendor: Beta Networks"])
        self.assertEqual([label for _, label in groups["Organisation staff"]],
                         ["Sami Support (sup)", "Tania Manager (tm)"])  # no vendor name for staff
        self.assertEqual([label for _, label in groups["Vendor: Acme Software"]], ["Vikram Acme (va) · Acme Software"])

    def test_rendered_options_carry_vendor_for_the_script(self):
        html = str(self.form()["assignee"])
        self.assertIn(f'value="{self.va.pk}" data-vendor="{self.acme.pk}"', html)
        self.assertNotIn(f'value="{self.sup.pk}" data-vendor', html)
        self.assertIn("data-assignee-select", html)
        self.assertIn('<optgroup label="Vendor: Acme Software">', html)

    def test_form_validates_vendor_user_choice(self):
        ok = self.form({"assignee": self.va.pk, "vendor": ""})
        self.assertTrue(ok.is_valid(), ok.errors)
        self.assertEqual(ok.cleaned_data["assignee"], self.va)
        bad = self.form({"assignee": self.va.pk, "vendor": self.beta.pk})
        self.assertFalse(bad.is_valid())
        self.assertIn("works for Acme Software", bad.errors["vendor"][0])
        tampered = self.form({"assignee": self.req.pk, "vendor": ""})  # not assignable
        self.assertFalse(tampered.is_valid())


class AssignViewTests(VendorAssignmentBase):
    def post(self, **data):
        return self.client.post(reverse("tickets:ticket_assign", args=[self.ticket.pk]), data, follow=True)

    def test_ticket_manager_assigns_vendor_user_from_the_ticket_page(self):
        self.login(self.tm)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertContains(page, "Vendor: Acme Software")
        with self.captureOnCommitCallbacks(execute=True):
            r = self.post(assignee=self.va.pk, vendor="")
        self.assertContains(r, "Assignment updated.")
        self.assertEqual((self.fresh().assignee, self.fresh().vendor), (self.va, self.acme))
        self.assertContains(r, "Acme Software</span>")  # vendor shown under the assignee name

    def test_mismatched_vendor_is_explained(self):
        self.login(self.tm)
        r = self.post(assignee=self.va.pk, vendor=self.beta.pk)
        self.assertContains(r, "works for Acme Software")
        self.assertIsNone(self.fresh().assignee)

    def test_roles_without_assign_permission_still_refused(self):
        for user in (self.req, self.va):
            self.login(user)
            r = self.client.post(reverse("tickets:ticket_assign", args=[self.ticket.pk]),
                                 {"assignee": self.va.pk, "vendor": ""})
            self.assertIn(r.status_code, (403, 404))
        self.assertIsNone(self.fresh().assignee)


class VendorAssigneeExperienceTests(VendorAssignmentBase):
    def setUp(self):
        super().setUp()
        with self.captureOnCommitCallbacks(execute=True):
            services.assign_ticket(ticket=self.ticket, actor=self.tm, assignee=self.va, vendor=None)

    def test_vendor_user_is_notified_and_can_open_and_work_the_ticket(self):
        self.assertTrue(Notification.objects.filter(recipient=self.va, event_type="ticket_assigned").exists())
        self.assertTrue(any(self.ticket.number in m.subject for m in mail.outbox if "va@example.test" in m.to))
        self.login(self.va)
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk])).status_code, 200)
        self.client.post(reverse("tickets:ticket_status", args=[self.ticket.pk]), {"status": "in_progress"})
        self.assertEqual(self.fresh().status, S.IN_PROGRESS)

    def test_other_vendor_cannot_see_it(self):
        self.login(self.vb)
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk])).status_code, 404)

    def test_assigned_to_me_scope_and_dashboard_tile(self):
        self.login(self.va)
        r = self.client.get(reverse("tickets:ticket_list"), {"scope": "assigned"})
        self.assertEqual(r.context["scope"], "assigned")
        self.assertEqual([t.pk for t in r.context["tickets"]], [self.ticket.pk])
        home = self.client.get(reverse("dashboard:home"))
        self.assertEqual(home.context["my_open"], 1)

    def test_list_filter_and_lists_show_vendor_with_the_name(self):
        self.login(self.tm)
        r = self.client.get(reverse("tickets:ticket_list"))
        self.assertContains(r, "Acme Software</span>")
        form = TicketFilterForm(user=self.tm)
        self.assertIn((str(self.va.pk), "Vikram Acme (va) · Acme Software"), form.fields["assignee"].choices)
        filtered = self.client.get(reverse("tickets:ticket_list"), {"assignee": self.va.pk})
        self.assertEqual([t.pk for t in filtered.context["tickets"]], [self.ticket.pk])

    def test_reports_label_vendor_assignee(self):
        from apps.reports import services as report_services
        from apps.reports.services import ReportFilters

        admin = User.objects.create_superuser("root", "root@example.test", PW)
        result = report_services.employee_report(admin, ReportFilters())
        row = next(r for r in result.sections[0].rows if r[0].startswith("Vikram Acme"))
        self.assertEqual((row[0], row[2]), ("Vikram Acme · Acme Software", "Vendor: Acme Software"))
        tickets = report_services.ticket_report(admin, ReportFilters())
        self.assertIn("Vikram Acme · Acme Software", [r[7] for r in tickets.sections[-1].rows])

    def test_requester_sees_vendor_assignee_on_own_ticket(self):
        self.login(self.req)
        self.assertContains(self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk])), "Vikram Acme")
