"""Item 4 (approved 16 Dec 2026): "New ticket" goes to the ticket assigners of the category's handling departments.

docs/NEW_TICKET_NOTIFICATION_RECIPIENTS.md parts C and D (D.5 testing requirements). Invented people and departments
only (the department name "ICT Development" is the owner's own example). Notification recipients only: assignment,
routing, visibility, permissions, SLA and workflow are not affected.
"""
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Department
from apps.audit_logs.models import AuditLog
from apps.notifications import receivers
from apps.notifications.models import EmailStatus, EventType, Notification, NotificationPreference
from apps.notifications.services import users_with_permission
from apps.operations import services as ops
from apps.tickets import services as ts
from apps.tickets.forms import TicketCreateForm
from apps.tickets.models import Category, CategoryHandlingDepartment, Ticket
from apps.vendors.models import Vendor
from tests.test_load_test_optimizations import RecipientWorld
from tests.test_phase6 import PW, cat, make_user

User = get_user_model()

EVERY_ASSIGNER = {"rahim", "sami", "nadia", "lina", "tania"}  # active internal holders of assign_ticket (C.12)


class People(TestCase):
    """The people of C.12."""

    def setUp(self):
        dept = Department.objects.create
        self.division = dept(name="ICT Division", code="ICTD")
        self.development = dept(name="ICT Development", code="ICTDEV", parent=self.division)
        self.network_dept = dept(name="IT Network", code="ITNET", parent=self.division)
        self.infra = dept(name="IT Infrastructure", code="ITINF", parent=self.division)
        self.billing = dept(name="Billing Section", code="BILL")
        self.finance = dept(name="Finance Section", code="FIN")
        self.rahim = make_user("rahim", "Ticket Manager", department=self.development)
        self.karim = make_user("karim", "Support Staff", department=self.development)
        self.omar = make_user("omar", "Ticket Manager", department=self.development, is_active=False)
        self.sami = make_user("sami", "System Administrator", department=self.division)
        self.nadia = make_user("nadia", "Ticket Manager", department=self.network_dept)
        self.lina = make_user("lina", "Ticket Manager")
        self.tania = make_user("tania", "Ticket Manager", department=self.billing)
        self.polash = make_user("polash", "Support Staff", department=self.infra)
        self.mina = make_user("mina", "Requester", department=self.finance)
        self.vendor = Vendor.objects.create(name="Example Vendor Ltd", status="active")
        self.vuser = make_user("vuser", "Vendor User", vendor=self.vendor, department=self.development)
        top = Category.objects.create
        self.software = top(name="Example software")
        self.printers = top(name="Example printers")
        self.network = top(name="Example network")
        self.wifi = top(name="Example Wi-Fi", parent=self.network)
        self.other = top(name="Example other")
        Notification.objects.all().delete()

    # ------------------------------------------------------------------ helpers
    def map(self, category, *departments):
        for d in departments:
            CategoryHandlingDepartment.objects.create(category=category, department=d)

    def raise_ticket(self, category, subcategory=None, actor=None, requester=None):
        actor = actor or self.mina
        return ts.create_ticket(actor=actor, requester=requester or actor, title="Example fault", description="Details",
                                category=category, subcategory=subcategory)

    def new_ticket_alerts(self, ticket=None):
        qs = Notification.objects.filter(event_type=EventType.TICKET_CREATED, title__startswith="New ticket")
        if ticket is not None:
            qs = qs.filter(object_id=str(ticket.pk))
        return qs

    def told(self, ticket=None):
        return set(self.new_ticket_alerts(ticket).values_list("recipient__username", flat=True))


# ====================================================================== C.12 scenarios
class ScenarioTests(People):
    def test_1_mapped_category_with_eligible_assigner(self):
        self.map(self.software, self.development)
        self.assertEqual(self.told(self.raise_ticket(self.software)), {"rahim"})

    def test_2_mapped_department_without_assigner_falls_back_to_every_assigner(self):
        self.map(self.printers, self.infra)  # only Polash (Support Staff, no assign permission)
        self.assertEqual(self.told(self.raise_ticket(self.printers)), EVERY_ASSIGNER)

    def test_2_inactive_assigner_only_also_falls_back(self):
        lone = Department.objects.create(name="Example Lone Section", code="LONE")
        make_user("gone", "Ticket Manager", department=lone, is_active=False)
        self.map(self.printers, lone)
        self.assertEqual(self.told(self.raise_ticket(self.printers)), EVERY_ASSIGNER)

    def test_3a_parent_department_does_not_include_sub_departments(self):
        self.map(self.network, self.division)
        self.assertEqual(self.told(self.raise_ticket(self.network)), {"sami"})

    def test_3b_sub_department_only_when_mapped_explicitly(self):
        self.map(self.network, self.division, self.network_dept)
        self.assertEqual(self.told(self.raise_ticket(self.network)), {"sami", "nadia"})

    def test_3c_subcategory_mapping_wins_over_the_parent(self):
        self.map(self.network, self.division)
        self.map(self.wifi, self.network_dept)
        self.assertEqual(self.told(self.raise_ticket(self.network, self.wifi)), {"nadia"})
        self.assertEqual(self.told(self.raise_ticket(self.network)), {"sami"})

    def test_subcategory_without_mapping_uses_the_parent(self):
        self.map(self.network, self.division)
        self.assertEqual(self.told(self.raise_ticket(self.network, self.wifi)), {"sami"})

    def test_4_unmapped_category_notifies_every_assigner(self):
        self.assertEqual(self.told(self.raise_ticket(self.other)), EVERY_ASSIGNER)

    def test_5_assignee_is_added_when_a_ticket_already_has_one(self):
        self.map(self.software, self.development)
        ticket = self.raise_ticket(self.software)
        ticket.assignee = self.karim  # cannot happen at creation today (R5)
        names = {u.username for u in receivers.new_ticket_alert_recipients(ticket)}
        self.assertEqual(names, {"rahim", "karim"})

    def test_6_responsible_department_assigns_nothing(self):
        self.map(self.software, self.development)
        ticket = Ticket.objects.get(pk=self.raise_ticket(self.software).pk)
        self.assertEqual((ticket.assignee_id, ticket.vendor_id, ticket.status), (None, None, Ticket.Status.NEW))

    def test_7a_U1_actor_is_the_only_eligible_assigner_nobody_else_is_told(self):
        self.map(self.software, self.development)
        ticket = self.raise_ticket(self.software, actor=self.rahim, requester=self.mina)
        self.assertEqual(self.told(ticket), set())  # no fallback (U1), actor never told
        raised = Notification.objects.filter(title__endswith="raised for you")
        self.assertEqual(set(raised.values_list("recipient__username", flat=True)), {"mina"})

    def test_7b_Q4_rejected_eligible_requester_gets_both_notifications(self):
        self.map(self.software, self.development)
        ticket = self.raise_ticket(self.software, actor=self.karim, requester=self.rahim)
        mine = Notification.objects.filter(recipient=self.rahim, object_id=str(ticket.pk))
        self.assertEqual(sorted(n.title for n in mine),
                         sorted([f"New ticket {ticket.number}", f"Ticket {ticket.number} raised for you"]))
        self.assertEqual(self.told(ticket), {"rahim"})

    def test_7c_preferences_still_apply(self):
        self.map(self.software, self.development)
        NotificationPreference.objects.update_or_create(user=self.rahim, defaults={"email_new_tickets": False})
        note = self.new_ticket_alerts(self.raise_ticket(self.software)).get()
        self.assertEqual((note.recipient, note.email_status), (self.rahim, EmailStatus.SKIPPED))
        NotificationPreference.objects.filter(user=self.rahim).update(email_new_tickets=True)
        note = self.new_ticket_alerts(self.raise_ticket(self.software)).get()
        self.assertEqual(note.email_status, EmailStatus.PENDING)

    def test_8_Q3_approved_vendor_ticket_uses_the_same_rule(self):
        self.map(self.software, self.development)
        ticket = self.raise_ticket(self.software, actor=self.vuser)
        self.assertEqual(self.told(ticket), set())  # awaiting approval: no "New ticket" yet
        ts.approve_ticket(ticket=Ticket.objects.get(pk=ticket.pk), actor=self.tania)
        self.assertEqual(self.told(ticket), {"rahim"})
        approved = Notification.objects.filter(title=f"{ticket.number} was approved")
        self.assertEqual(set(approved.values_list("recipient__username", flat=True)), {"vuser"})

    def test_8_approved_vendor_ticket_unmapped_reaches_every_assigner_but_the_approver(self):
        ticket = self.raise_ticket(self.other, actor=self.vuser)
        ts.approve_ticket(ticket=Ticket.objects.get(pk=ticket.pk), actor=self.tania)
        self.assertEqual(self.told(ticket), EVERY_ASSIGNER - {"tania"})


# ====================================================================== U2, inactive, edge cases
class InactiveAndEdgeTests(People):
    def test_U2_subcategory_with_only_inactive_departments_uses_the_parent(self):
        self.map(self.network, self.division)
        self.map(self.wifi, self.network_dept)
        self.network_dept.is_active = False
        self.network_dept.save()
        self.assertEqual(self.told(self.raise_ticket(self.network, self.wifi)), {"sami"})

    def test_U2_parent_also_inactive_falls_back_to_every_assigner(self):
        self.map(self.network, self.division)
        self.map(self.wifi, self.network_dept)
        Department.objects.filter(pk__in=[self.division.pk, self.network_dept.pk]).update(is_active=False)
        self.assertEqual(self.told(self.raise_ticket(self.network, self.wifi)), EVERY_ASSIGNER)

    def test_inactive_department_beside_an_active_one_is_ignored(self):
        self.map(self.network, self.division, self.network_dept)
        Department.objects.filter(pk=self.network_dept.pk).update(is_active=False)
        self.assertEqual(self.told(self.raise_ticket(self.network)), {"sami"})

    def test_vendor_users_and_users_without_permission_are_never_told(self):
        self.map(self.software, self.development)  # vuser, karim, omar are in ICT Development
        ticket = self.raise_ticket(self.software)
        self.assertFalse(Notification.objects.filter(recipient__in=[self.vuser, self.karim, self.omar],
                                                     object_id=str(ticket.pk)).exists())

    def test_one_new_ticket_alert_per_person(self):
        self.map(self.network, self.division, self.network_dept)
        ticket = self.raise_ticket(self.network)
        names = list(self.new_ticket_alerts(ticket).values_list("recipient__username", flat=True))
        self.assertEqual(sorted(names), sorted(set(names)))
        ticket.assignee = self.sami  # assignee already among the department's assigners
        self.assertEqual(len(receivers.new_ticket_alert_recipients(ticket)), 3)  # may repeat; notify() de-duplicates
        Notification.objects.all().delete()
        receivers._send(ticket, receivers.new_ticket_alert_recipients(ticket), EventType.TICKET_CREATED, "New ticket x",
                        "m", self.mina)
        self.assertEqual(Notification.objects.filter(recipient=self.sami).count(), 1)

    def test_assigner_who_cannot_see_the_ticket_does_not_count(self):
        """A custom role with assign_ticket but no view_all_tickets: not eligible, so the Q2 fallback applies (D.2)."""
        from django.contrib.auth.models import Group
        role = Group.objects.create(name="Example dispatcher")
        role.permissions.add(Permission.objects.get(codename="assign_ticket", content_type__app_label="tickets"))
        lone = Department.objects.create(name="Example Dispatch", code="DISP")
        make_user("disp", department=lone).groups.add(role)
        self.map(self.printers, lone)
        self.assertEqual(self.told(self.raise_ticket(self.printers)), EVERY_ASSIGNER)  # disp cannot see it

    def test_department_in_use_cannot_be_deleted_and_category_delete_removes_links(self):
        self.map(self.other, self.billing)
        with self.assertRaises(ProtectedError):
            self.billing.delete()
        other_pk = self.other.pk
        self.other.delete()
        self.assertFalse(CategoryHandlingDepartment.objects.filter(category_id=other_pk).exists())

    def test_same_department_cannot_be_mapped_twice(self):
        self.map(self.other, self.billing)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.map(self.other, self.billing)

    def test_ticket_assigners_are_the_same_people_as_users_with_permission(self):
        self.assertEqual(set(ts.ticket_assigners()), set(users_with_permission("tickets", "assign_ticket")))
        self.assertEqual({u.username for u in ts.ticket_assigners()}, EVERY_ASSIGNER)


# ====================================================================== rollback switch
class SwitchTests(People):
    @override_settings(NEW_TICKET_ALERTS_BY_DEPARTMENT=False)
    def test_switch_off_notifies_every_assigner_even_when_mapped(self):
        self.map(self.software, self.development)
        self.assertEqual(self.told(self.raise_ticket(self.software)), EVERY_ASSIGNER)

    @override_settings(NEW_TICKET_ALERTS_BY_DEPARTMENT=False)
    def test_switch_off_is_shown_on_system_status(self):
        checks = {c.title: c for c in ops.configuration_checks()}
        self.assertEqual(checks["New-ticket alerts by department"].state, "info")
        self.assertNotIn("Categories without a handling department", checks)


# ====================================================================== identical to before where not mapped
def previous_new_ticket_recipients(ticket):
    """The rule before item 4: every active internal holder of assign_ticket."""
    return list(users_with_permission("tickets", "assign_ticket"))


class SameAsBeforeTests(RecipientWorld):
    """The story of test_load_test_optimizations (create, assign, comments, status, vendor assignment, vendor ticket
    approval) compared with the previous rule."""

    def previous(self):
        return mock.patch.object(receivers, "new_ticket_alert_recipients", side_effect=previous_new_ticket_recipients)

    def test_unmapped_categories_reach_exactly_the_same_people_as_before(self):
        before = self.run_story(self.previous())
        after = self.run_story()
        self.assertEqual(after, before)
        self.assertTrue(any(row[2].startswith("New ticket") for row in after))

    def test_mapping_changes_only_the_new_ticket_alert(self):
        development = Department.objects.create(name="ICT Development", code="ICTDEV")
        User.objects.filter(pk=self.tm.pk).update(department=development)
        CategoryHandlingDepartment.objects.create(category=cat(), department=development)
        before = self.run_story(self.previous())
        after = self.run_story()

        def others(rows):
            return [r for r in rows if not r[2].startswith("New ticket")]
        self.assertEqual(others(after), others(before))
        self.assertGreater(len(others(after)), 10)
        self.assertEqual({r[0] for r in after if r[2].startswith("New ticket")}, {"tm"})
        self.assertGreater(len({r[0] for r in before if r[2].startswith("New ticket")}), 1)

    @override_settings(NEW_TICKET_ALERTS_BY_DEPARTMENT=False)
    def test_switch_off_with_a_mapping_is_exactly_as_before(self):
        development = Department.objects.create(name="ICT Development", code="ICTDEV")
        CategoryHandlingDepartment.objects.create(category=cat(), department=development)
        self.assertEqual(self.run_story(), self.run_story(self.previous()))


# ====================================================================== creation and assignment unchanged
class CreationAndAssignmentUnchangedTests(People):
    def test_ticket_form_still_asks_only_for_category_and_subcategory(self):
        self.assertEqual(list(TicketCreateForm.Meta.fields),
                         ["title", "description", "category", "subcategory", "priority", "requester"])
        self.client.login(username="mina", password=PW)
        page = self.client.get(reverse("tickets:ticket_create")).content.decode()
        self.assertNotIn("handling", page.lower())

    def test_ticket_is_created_unassigned_through_the_page(self):
        self.map(self.software, self.development)
        self.client.login(username="mina", password=PW)
        response = self.client.post(reverse("tickets:ticket_create"), {
            "title": "Example page ticket", "description": "Details", "category": self.software.pk})
        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get(title="Example page ticket")
        self.assertEqual((ticket.assignee_id, ticket.vendor_id, ticket.status), (None, None, Ticket.Status.NEW))
        self.assertEqual(self.told(ticket), {"rahim"})

    def test_assigners_can_still_assign_anyone_eligible(self):
        self.map(self.software, self.development)
        ticket = self.raise_ticket(self.software)
        everyone = set(ts.assignable_users(self.nadia).values_list("username", flat=True))
        self.assertTrue({"rahim", "nadia", "lina", "polash", "vuser"} <= everyone)  # not only the mapped department
        ts.assign_ticket(ticket=Ticket.objects.get(pk=ticket.pk), actor=self.nadia, assignee=self.polash, vendor=None)
        self.assertEqual(Ticket.objects.get(pk=ticket.pk).assignee, self.polash)
        ts.assign_ticket(ticket=Ticket.objects.get(pk=ticket.pk), actor=self.tania, assignee=self.vuser,
                         vendor=self.vendor)
        self.assertEqual(Ticket.objects.get(pk=ticket.pk).assignee, self.vuser)

    def test_visibility_is_unchanged_by_a_mapping(self):
        ticket = self.raise_ticket(self.software)
        before = {u.username for u in User.objects.all() if ts.visible_tickets(u).filter(pk=ticket.pk).exists()}
        self.map(self.software, self.development)
        after = {u.username for u in User.objects.all() if ts.visible_tickets(u).filter(pk=ticket.pk).exists()}
        self.assertEqual(after, before)


# ====================================================================== configuration UI, audit, list, status
class ConfigurationTests(People):
    def setUp(self):
        super().setUp()
        self.admin_user = make_user("cfgadmin", "System Administrator")
        self.auditor = make_user("aud", "Auditor")

    def form_data(self, category, departments, **extra):
        data = {"name": category.name, "parent": category.parent_id or "", "is_active": "on",
                "handling_departments": [d.pk for d in departments]}
        data.update(extra)
        return data

    def test_admin_maps_departments_and_it_is_audited(self):
        self.client.login(username="cfgadmin", password=PW)
        url = reverse("tickets:category_update", args=[self.software.pk])
        page = self.client.get(url).content.decode()
        self.assertIn("ICT Division / ICT Development", page)
        self.assertIn("new-ticket alerts only", page)
        response = self.client.post(url, self.form_data(self.software, [self.development, self.network_dept]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(set(self.software.handling_departments.all()), {self.development, self.network_dept})
        log = AuditLog.objects.filter(object_id=str(self.software.pk)).latest("pk")
        self.assertEqual(log.changes["handling_departments"], [[], ["ICT Development", "IT Network"]])
        self.client.post(url, self.form_data(self.software, []))
        self.assertFalse(self.software.handling_departments.exists())

    def test_new_subcategory_can_be_mapped_when_created(self):
        self.client.login(username="cfgadmin", password=PW)
        response = self.client.post(reverse("tickets:category_create"), {
            "name": "Example VPN", "parent": self.network.pk, "is_active": "on",
            "handling_departments": [self.network_dept.pk]})
        self.assertEqual(response.status_code, 302)
        vpn = Category.objects.get(name="Example VPN")
        self.assertEqual(list(vpn.handling_departments.all()), [self.network_dept])
        log = AuditLog.objects.filter(object_id=str(vpn.pk)).latest("pk")
        self.assertEqual(log.changes["handling_departments"], [None, ["IT Network"]])

    def test_inactive_departments_are_offered_only_while_mapped(self):
        self.map(self.software, self.billing)
        Department.objects.filter(pk__in=[self.billing.pk, self.finance.pk]).update(is_active=False)
        self.client.login(username="cfgadmin", password=PW)
        page = self.client.get(reverse("tickets:category_update", args=[self.software.pk])).content.decode()
        self.assertIn("Billing Section (inactive - ignored)", page)
        self.assertNotIn("Finance Section", page)
        page = self.client.get(reverse("tickets:category_update", args=[self.other.pk])).content.decode()
        self.assertNotIn("Billing Section", page)
        # an inactive department cannot be newly mapped
        response = self.client.post(reverse("tickets:category_update", args=[self.other.pk]),
                                    self.form_data(self.other, [self.finance]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.other.handling_departments.exists())

    def test_users_without_change_category_cannot_map(self):
        for name in ("aud", "karim", "mina"):
            self.client.login(username=name, password=PW)
            response = self.client.post(reverse("tickets:category_update", args=[self.software.pk]),
                                        self.form_data(self.software, [self.development]))
            self.assertIn(response.status_code, (302, 403))
            self.assertFalse(self.software.handling_departments.exists(), name)

    def test_U3_list_shows_mapping_to_everyone_who_can_open_it(self):
        self.map(self.software, self.development)
        self.map(self.printers, self.infra)
        self.map(self.network, self.division)
        for name in ("cfgadmin", "aud", "karim", "rahim"):
            self.client.login(username=name, password=PW)
            page = self.client.get(reverse("tickets:category_list")).content.decode()
            self.assertIn("Handling departments", page, name)
            self.assertIn("ICT Development", page, name)
        self.client.login(username="mina", password=PW)
        self.assertEqual(self.client.get(reverse("tickets:category_list")).status_code, 403)

    def test_list_badges_and_filters(self):
        self.map(self.software, self.development)
        self.map(self.printers, self.infra)
        self.map(self.network, self.division)
        self.client.login(username="cfgadmin", password=PW)
        url = reverse("tickets:category_list")
        page = self.client.get(url).content.decode()
        self.assertIn("Uses parent:", page)  # Wi-Fi uses Network's mapping
        self.assertIn("Not mapped · all assigners notified", page)
        self.assertIn("No active assigner · all assigners notified", page)
        context = self.client.get(url).context
        self.assertEqual(context["attention_count"], 1)
        unmapped_names = {c.name for c in Category.objects.filter(is_active=True)
                          if ts.category_handling_status([c])[c.pk]["source"] == "none"}
        self.assertIn("Example other", unmapped_names)
        self.assertEqual(context["unmapped_count"], len(unmapped_names))
        page = self.client.get(url, {"mapping": "attention"}).content.decode()
        self.assertIn("Example printers", page)
        self.assertNotIn("Example other", page)
        page = self.client.get(url, {"mapping": "unmapped"}).content.decode()
        self.assertIn("Example other", page)
        self.assertNotIn("Example printers", page)
        self.assertNotIn("Example Wi-Fi", page)

    def test_list_query_count_does_not_grow_with_categories(self):
        self.client.login(username="cfgadmin", password=PW)
        url = reverse("tickets:category_list")
        self.client.get(url)
        before = self._count(url)
        for i in range(10):
            c = Category.objects.create(name=f"Example extra {i}")
            CategoryHandlingDepartment.objects.create(category=c, department=self.billing)
            Category.objects.create(name=f"Example extra child {i}", parent=c)
        self.assertEqual(self._count(url), before)

    def _count(self, url):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(url)
        return len(ctx.captured_queries)

    def test_system_status_lines(self):
        checks = {c.title: c for c in ops.configuration_checks()}
        self.assertEqual(checks["Categories without a handling department"].state, "info")
        self.assertNotIn("Handling departments without an active ticket assigner", checks)
        for category in Category.objects.filter(is_active=True, parent__isnull=True):
            self.map(category, self.development)
        checks = {c.title: c for c in ops.configuration_checks()}
        self.assertEqual(checks["Categories without a handling department"].state, "ok")
        self.map(self.wifi, self.infra)
        checks = {c.title: c for c in ops.configuration_checks()}
        self.assertEqual(checks["Handling departments without an active ticket assigner"].state, "warn")
        self.assertIn("Example Wi-Fi", checks["Handling departments without an active ticket assigner"].detail)

    def test_django_admin_shows_mapping_read_only(self):
        self.map(self.software, self.development)
        superuser = User.objects.create_superuser("root1", "root1@example.test", PW)
        self.client.force_login(superuser)
        page = self.client.get(reverse("admin:tickets_category_change", args=[self.software.pk]))
        self.assertContains(page, "ICT Development")
        self.assertNotContains(page, 'name="handling_links-0-department"')


class MigrationTests(TestCase):
    def test_no_missing_migrations(self):
        call_command("makemigrations", "--check", "--dry-run", verbosity=0)
