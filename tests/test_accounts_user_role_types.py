"""User type and role audience (owner request, Dec 2026).

Users: "User type" drop-down on the user form - Internal organisation user (Titas Gas) or Vendor user. Only roles for
that type are listed; "Vendor organisation" is shown (and required) only for vendor users and cleared for internal ones.
Roles: every role is for internal organisation users or for vendor users (accounts.RoleProfile, migrations 0008/0009).
Roles for vendor users only offer the vendor-safe Tickets / Incidents / Knowledge base permissions. Vendor users with a
custom vendor role keep today's rules: they see only their vendor's tickets and incidents, and tickets they raise wait
for approval by the organisation.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.accounts import services
from apps.accounts.models import RoleProfile
from apps.accounts.roles import DEFAULT_ROLE_NAMES, VENDOR_PERMISSION_NOTES, VENDOR_ROLE_PERMISSION_MODULES
from apps.audit_logs.models import AuditLog
from apps.incidents import services as incident_services
from apps.tickets import services as ticket_services
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
NEW_PW = "Qz7#mRkw-Tx4"


def perm(full):
    app_label, codename = full.split(".")
    return Permission.objects.get(content_type__app_label=app_label, codename=codename)


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


class Base(TestCase):
    def setUp(self):
        self.admin = make_user("adm", "System Administrator")
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.other = Vendor.objects.create(name="Other Co", status="active")
        self.client.force_login(self.admin)

    def vendor_role(self, name="Vendor Lead", perms=("tickets.view_ticket", "tickets.add_ticket")):
        return services.create_role(actor=self.admin, name=name, permissions=[perm(p) for p in perms], audience="vendor")

    def user_payload(self, **kw):
        data = {"username": "new.person", "first_name": "Nila", "last_name": "Example", "email": "nila@example.test",
                "is_active": "on", "password1": NEW_PW, "password2": NEW_PW}
        data.update(kw)
        return data


class RoleAudienceDataTests(Base):
    def test_default_roles_have_profiles(self):
        audiences = {p.role.name: p.audience for p in RoleProfile.objects.select_related("role")}
        self.assertEqual(audiences["Vendor User"], "vendor")
        for name in ("System Administrator", "Ticket Manager", "Support Staff", "Vendor Manager", "Requester", "Auditor"):
            self.assertEqual(audiences[name], "internal", name)

    def test_role_without_profile_falls_back(self):
        loose = Group.objects.create(name="Made Elsewhere")
        self.assertEqual(services.role_audience(loose), "internal")
        RoleProfile.objects.filter(role__name="Vendor User").delete()
        self.assertEqual(services.role_audience(Group.objects.get(name="Vendor User")), "vendor")
        self.assertIn("Vendor User", services.roles_for("vendor").values_list("name", flat=True))
        self.assertIn("Made Elsewhere", services.roles_for("internal").values_list("name", flat=True))


class VendorRolePermissionTests(Base):
    def test_vendor_roles_offer_every_ticket_incident_kb_permission(self):
        """Owner request (9 Dec 2026): all Tickets, Incidents and Knowledge base permissions, not a safe subset."""
        offered = {(p.content_type.app_label, p.codename) for p in services.assignable_permissions(self.admin, "vendor")}
        in_use = {(p.content_type.app_label, p.codename) for p in Permission.objects.filter(
            group__name__in=DEFAULT_ROLE_NAMES, content_type__app_label__in=VENDOR_ROLE_PERMISSION_MODULES).distinct()}
        self.assertEqual(offered, in_use)
        for full in ("tickets.approve_ticket", "tickets.assign_ticket", "tickets.view_internal_note", "tickets.close_ticket",
                     "tickets.reopen_ticket", "tickets.add_category", "incidents.assign_incident", "incidents.add_incident",
                     "knowledge_base.publish_kbarticle", "knowledge_base.view_internal_article"):
            self.assertIn(tuple(full.split(".")), offered, full)
        self.assertEqual({a for a, _ in offered}, set(VENDOR_ROLE_PERMISSION_MODULES))
        internal = set(services.assignable_permissions(self.admin).values_list("pk", flat=True))
        self.assertGreater(len(internal), len(offered))  # internal roles: every module
        self.assertNotIn(("accounts", "view_user"), offered)
        for key in VENDOR_PERMISSION_NOTES:
            self.assertIn(key, offered, key)

    def test_create_page_has_role_for_choice_and_marks_internal_only_permissions(self):
        r = self.client.get(reverse("accounts:role_create"))
        self.assertContains(r, 'name="audience"', count=2)
        self.assertContains(r, "Internal organisation users (Titas Gas)")
        self.assertContains(r, "Vendor users")
        self.assertContains(r, "data-internal-only")
        self.assertContains(r, "No effect for vendor users: tickets they raise are always approved by the organisation.")
        self.assertContains(r, "Shows internal notes on their vendor&#x27;s tickets to vendor staff.")
        groups = r.context["groups"]
        vendor_modules = {app for app, ok, _ in groups if ok}
        self.assertEqual(vendor_modules, set(VENDOR_ROLE_PERMISSION_MODULES))

    def test_create_vendor_role(self):
        r = self.client.post(reverse("accounts:role_create"), {
            "audience": "vendor", "name": "Vendor Lead",
            "permissions": [perm("tickets.view_ticket").pk, perm("incidents.view_incident").pk,
                            perm("knowledge_base.view_kbarticle").pk]})
        role = Group.objects.get(name="Vendor Lead")
        self.assertRedirects(r, reverse("accounts:role_detail", args=[role.pk]))
        self.assertEqual(role.profile.audience, "vendor")
        log = AuditLog.objects.filter(object_id=str(role.pk), action="create").get()
        self.assertEqual(log.changes["for"], [None, "Vendor users"])
        detail = self.client.get(reverse("accounts:role_detail", args=[role.pk]))
        self.assertContains(detail, "For vendor users")
        self.assertContains(self.client.get(reverse("accounts:role_list")), "For vendor users")

    def test_vendor_role_refuses_internal_permissions(self):
        for full in ("accounts.view_user", "vendors.view_vendor", "reports.view_ticket_reports"):
            r = self.client.post(reverse("accounts:role_create"), {
                "audience": "vendor", "name": "Bad Vendor Role", "permissions": [perm("tickets.view_ticket").pk, perm(full).pk]})
            self.assertEqual(r.status_code, 200, full)
            self.assertContains(r, "Roles for vendor users can only have")
        self.assertFalse(Group.objects.filter(name="Bad Vendor Role").exists())
        with self.assertRaises(ValidationError):
            services.create_role(actor=self.admin, name="Bad", permissions=[perm("accounts.view_user")], audience="vendor")
        with self.assertRaises(ValidationError):
            services.create_role(actor=self.admin, name="Bad", permissions=[perm("tickets.view_ticket")], audience="other")

    def test_internal_role_default_and_all_modules(self):
        self.client.post(reverse("accounts:role_create"), {
            "audience": "internal", "name": "Report Reader", "permissions": [perm("reports.view_ticket_reports").pk]})
        self.assertEqual(Group.objects.get(name="Report Reader").profile.audience, "internal")

    def test_change_audience_only_without_members(self):
        role = self.vendor_role()
        url = reverse("accounts:role_update", args=[role.pk])
        r = self.client.post(url, {"audience": "internal", "name": role.name, "permissions": [perm("reports.view_ticket_reports").pk]})
        self.assertRedirects(r, reverse("accounts:role_detail", args=[role.pk]))
        role.refresh_from_db()
        self.assertEqual(role.profile.audience, "internal")
        self.assertIn(["Vendor users", "Internal organisation users"],
                      [log.changes.get("for") for log in AuditLog.objects.filter(object_id=str(role.pk))])
        # back to vendor while it still has an internal-only permission: refused
        r = self.client.post(url, {"audience": "vendor", "name": role.name, "permissions": [perm("reports.view_ticket_reports").pk]})
        self.assertContains(r, "Roles for vendor users can only have")
        # with a member, the choice is locked
        role2 = self.vendor_role("Vendor Viewer", ("tickets.view_ticket",))
        make_user("vx", vendor=self.acme).groups.add(role2)
        page = self.client.get(reverse("accounts:role_update", args=[role2.pk]))
        self.assertTrue(page.context["form"].fields["audience"].disabled)
        self.assertContains(page, "Users have this role, so who it is for cannot change.")
        r = self.client.post(reverse("accounts:role_update", args=[role2.pk]),
                             {"audience": "internal", "name": role2.name, "permissions": [perm("tickets.view_ticket").pk]})
        self.assertEqual(services.role_audience(Group.objects.get(pk=role2.pk)), "vendor")  # disabled field ignored
        with self.assertRaises(ValidationError):
            services.update_role(actor=self.admin, role=role2, name=role2.name, permissions=[perm("tickets.view_ticket")],
                                 audience="internal")

    def test_delete_replacement_is_same_audience(self):
        role = self.vendor_role()
        member = make_user("vx", vendor=self.acme)
        member.groups.add(role)
        page = self.client.get(reverse("accounts:role_delete", args=[role.pk]))
        names = [g.name for g in page.context["form"].fields["replacement"].queryset]
        self.assertEqual(names, ["Vendor User"])
        with self.assertRaises(ValidationError):
            services.delete_role(actor=self.admin, role=role, replacement=Group.objects.get(name="Auditor"))
        services.delete_role(actor=self.admin, role=role, replacement=Group.objects.get(name="Vendor User"))
        self.assertEqual(list(member.groups.values_list("name", flat=True)), ["Vendor User"])
        internal_role = services.create_role(actor=self.admin, name="Helpdesk Lead", permissions=[perm("tickets.view_ticket")])
        self.assertNotIn("Vendor User", services.replacement_roles(internal_role).values_list("name", flat=True))


class UserTypeFormTests(Base):
    def test_form_has_user_type_and_hides_vendor_parts_for_internal(self):
        vrole = self.vendor_role()
        r = self.client.get(reverse("accounts:user_create"))
        self.assertContains(r, '<option value="internal" selected>Internal organisation user (Titas Gas)</option>', html=True)
        self.assertContains(r, '<option value="vendor">Vendor user</option>', html=True)
        self.assertContains(r, 'data-type-only="vendor" hidden', count=4)  # vendor field, 2 vendor roles, vendor hint
        options = {c.choice_label: aud for c, aud in r.context["form"].role_options()}
        self.assertEqual(options["Vendor User"], "vendor")
        self.assertEqual(options[vrole.name], "vendor")
        self.assertEqual(options["Ticket Manager"], "internal")
        self.assertContains(r, "data-user-type-form")

    def test_create_internal_user_clears_vendor(self):
        r = self.client.post(reverse("accounts:user_create"), self.user_payload(
            user_type="internal", vendor=self.acme.pk, roles=[Group.objects.get(name="Ticket Manager").pk]))
        u = User.objects.get(username="new.person")
        self.assertRedirects(r, reverse("accounts:user_detail", args=[u.pk]))
        self.assertIsNone(u.vendor)
        self.assertEqual(list(u.groups.values_list("name", flat=True)), ["Ticket Manager"])
        self.assertContains(self.client.get(reverse("accounts:user_detail", args=[u.pk])), "Internal organisation user (Titas Gas)")

    def test_create_vendor_user_with_custom_vendor_role(self):
        vrole = self.vendor_role()
        r = self.client.post(reverse("accounts:user_create"), self.user_payload(
            user_type="vendor", vendor=self.acme.pk, roles=[vrole.pk]))
        u = User.objects.get(username="new.person")
        self.assertRedirects(r, reverse("accounts:user_detail", args=[u.pk]))
        self.assertEqual((u.vendor, list(u.groups.values_list("name", flat=True))), (self.acme, ["Vendor Lead"]))
        log = AuditLog.objects.filter(object_id=str(u.pk), action="create", content_type__model="user").get()
        self.assertEqual(log.changes["user_type"], [None, "Vendor user"])
        self.assertContains(self.client.get(reverse("accounts:user_detail", args=[u.pk])), "Vendor user")

    def test_validation(self):
        vrole = self.vendor_role()
        tm = Group.objects.get(name="Ticket Manager").pk
        r = self.client.post(reverse("accounts:user_create"), self.user_payload(user_type="vendor", roles=[vrole.pk]))
        self.assertContains(r, "A vendor user must belong to a vendor organisation")
        r = self.client.post(reverse("accounts:user_create"), self.user_payload(user_type="vendor", vendor=self.acme.pk,
                                                                                roles=[vrole.pk, tm]))
        self.assertContains(r, "Vendor users can only have the roles for vendor users")
        self.assertContains(r, "Remove: Ticket Manager.")
        r = self.client.post(reverse("accounts:user_create"), self.user_payload(user_type="internal", roles=[vrole.pk]))
        self.assertContains(r, "Internal organisation users cannot have roles for vendor users. Remove: Vendor Lead.")
        r = self.client.post(reverse("accounts:user_create"), self.user_payload(user_type="partner"))
        self.assertContains(r, "Select a valid choice")
        self.assertFalse(User.objects.filter(username="new.person").exists())

    def test_edit_vendor_user_to_internal(self):
        u = make_user("vx", "Vendor User", vendor=self.acme)
        page = self.client.get(reverse("accounts:user_update", args=[u.pk]))
        self.assertEqual(page.context["form"]["user_type"].value(), "vendor")
        data = {"first_name": "V", "last_name": "X", "email": "vx@example.test", "is_active": "on",
                "user_type": "internal", "vendor": self.acme.pk, "roles": [Group.objects.get(name="Requester").pk]}
        r = self.client.post(reverse("accounts:user_update", args=[u.pk]), data)
        self.assertRedirects(r, reverse("accounts:user_detail", args=[u.pk]))
        u.refresh_from_db()
        self.assertEqual((u.vendor, list(u.groups.values_list("name", flat=True))), (None, ["Requester"]))

    def test_editor_without_role_permission_cannot_change_type_against_roles(self):
        tm = make_user("tm2", "Ticket Manager")
        tm.user_permissions.add(perm("accounts.change_user"), perm("accounts.view_user"))
        u = make_user("vx", "Vendor User", vendor=self.acme)
        self.client.force_login(tm)
        r = self.client.post(reverse("accounts:user_update", args=[u.pk]), {
            "first_name": "V", "last_name": "X", "email": "vx@example.test", "is_active": "on", "user_type": "internal"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Internal organisation users cannot have roles for vendor users")
        u.refresh_from_db()
        self.assertEqual(u.vendor, self.acme)


class VendorCustomRoleAccessTests(Base):
    """A vendor user whose only role is a custom vendor role keeps the vendor rules."""

    def setUp(self):
        super().setUp()
        role = self.vendor_role("Vendor Desk", ("tickets.view_ticket", "tickets.add_ticket", "tickets.add_ticketcomment",
                                                "incidents.view_incident", "incidents.view_incidentupdate",
                                                "knowledge_base.view_kbarticle"))
        self.vu = make_user("vdesk", vendor=self.acme)
        self.vu.groups.add(role)
        self.category = Category.objects.filter(parent__isnull=True).first()

    def test_ticket_raised_waits_for_organisation_approval(self):
        self.client.force_login(self.vu)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(reverse("tickets:ticket_create"), {"title": "Sync fails", "description": "Since update",
                                                                    "category": self.category.pk, "subcategory": ""})
        t = Ticket.objects.order_by("-pk").first()
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertEqual((t.status, t.vendor, t.requester, t.requires_approval),
                         (Ticket.Status.APPROVAL, self.acme, self.vu, True))
        self.assertFalse(ticket_services.can_approve(self.vu, t))
        self.assertTrue(ticket_services.can_approve(self.admin, t))
        tm = make_user("tm", "Ticket Manager")
        self.assertTrue(ticket_services.can_approve(tm, t))

    def test_sees_only_own_vendor_tickets_and_incidents(self):
        req = make_user("req", "Requester")
        mine = ticket_services.create_ticket(actor=self.vu, requester=self.vu, title="Mine", description="x",
                                             category=self.category)
        theirs = ticket_services.create_ticket(actor=req, requester=req, title="Internal", description="x",
                                               category=self.category)
        visible = set(ticket_services.visible_tickets(self.vu).values_list("pk", flat=True))
        self.assertIn(mine.pk, visible)
        self.assertNotIn(theirs.pk, visible)
        self.client.force_login(self.vu)
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[theirs.pk])).status_code, 404)
        own = incident_services.declare_incident(actor=self.admin, title="Acme outage", description="Down", vendor=self.acme)
        other = incident_services.declare_incident(actor=self.admin, title="Other outage", description="Down", vendor=self.other)
        r = self.client.get(reverse("incidents:incident_list"))
        self.assertContains(r, "Acme outage")
        self.assertNotContains(r, "Other outage")
        self.assertEqual(self.client.get(reverse("incidents:incident_detail", args=[other.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("incidents:incident_detail", args=[own.pk])).status_code, 200)

    def test_no_internal_notes_or_admin_pages(self):
        self.client.force_login(self.vu)
        self.assertEqual(self.client.get(reverse("accounts:user_list")).status_code, 403)
        self.assertFalse(self.vu.has_perm("tickets.view_internal_note"))
        self.assertFalse(self.vu.has_perm("tickets.approve_ticket"))


class VendorRoleAllPermissionsTests(Base):
    """A vendor role with every Tickets/Incidents/KB permission: the fixed vendor rules still hold."""

    def setUp(self):
        super().setUp()
        role = services.create_role(actor=self.admin, name="Vendor Everything",
                                    permissions=list(services.assignable_permissions(self.admin, "vendor")), audience="vendor")
        self.vu = make_user("vall", vendor=self.acme)
        self.vu.groups.add(role)
        self.category = Category.objects.filter(parent__isnull=True).first()

    def test_create_vendor_role_with_all_permissions_on_the_page(self):
        ids = list(services.assignable_permissions(self.admin, "vendor").values_list("pk", flat=True))
        r = self.client.post(reverse("accounts:role_create"), {"audience": "vendor", "name": "Vendor All", "permissions": ids})
        role = Group.objects.get(name="Vendor All")
        self.assertRedirects(r, reverse("accounts:role_detail", args=[role.pk]))
        self.assertEqual(role.permissions.count(), len(ids))

    def test_tickets_still_need_organisation_approval_and_stay_vendor_scoped(self):
        self.assertTrue(self.vu.has_perm("tickets.approve_ticket"))
        t = ticket_services.create_ticket(actor=self.vu, requester=self.vu, title="Mine", description="x", category=self.category)
        self.assertEqual((t.status, t.vendor, t.requires_approval), (Ticket.Status.APPROVAL, self.acme, True))
        self.assertFalse(ticket_services.can_approve(self.vu, t))
        with self.assertRaises(Exception):
            ticket_services.approve_ticket(actor=self.vu, ticket=t)
        t.refresh_from_db()
        self.assertEqual(t.status, Ticket.Status.APPROVAL)
        req = make_user("req", "Requester")
        other = ticket_services.create_ticket(actor=req, requester=req, title="Internal", description="x", category=self.category)
        self.assertNotIn(other.pk, set(ticket_services.visible_tickets(self.vu).values_list("pk", flat=True)))
        self.assertEqual(ticket_services.bulk_actions(self.vu), {})
        self.client.force_login(self.vu)
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[other.pk])).status_code, 404)

    def test_incidents_stay_vendor_scoped(self):
        other = incident_services.declare_incident(actor=self.admin, title="Other outage", description="Down", vendor=self.other)
        self.assertNotIn(other.pk, set(incident_services.visible_incidents(self.vu).values_list("pk", flat=True)))

    def test_kb_publish_and_edit_rules_still_apply(self):
        from apps.knowledge_base import services as kb
        from apps.knowledge_base.models import KBArticle
        self.assertTrue(self.vu.has_perm("knowledge_base.publish_kbarticle"))
        own = KBArticle(author=self.vu, status=KBArticle.Status.REVIEW)
        self.assertFalse(kb.can_transition(self.vu, own, KBArticle.Status.PUBLISHED))
        self.assertFalse(kb.can_edit(self.vu, KBArticle(author=self.admin, status=KBArticle.Status.DRAFT)))

    def test_still_no_administration_or_reports(self):
        self.client.force_login(self.vu)
        self.assertEqual(self.client.get(reverse("accounts:user_list")).status_code, 403)
        self.assertNotEqual(self.client.get(reverse("reports:index")).status_code, 200)
