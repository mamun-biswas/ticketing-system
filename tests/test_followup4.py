"""Follow-up to Phase 4: (1) new category/subcategory from the ticket form, (2) vendor users."""
import shutil
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import ProtectedError
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.audit_logs.models import AuditLog
from apps.tickets import services
from apps.tickets.models import Category, Ticket, TicketComment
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


def new_ticket(requester, **kw):
    kw.setdefault("category", cat())
    return services.create_ticket(actor=requester, requester=requester, title=kw.pop("title", "Report fails"),
                                  description="Details", **kw)


def logs(**kw):
    return AuditLog.objects.filter(**kw)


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


# =========================================================== (1) categories from the ticket form
class InlineCategoryTests(TestCase):
    def setUp(self):
        self.tm = make_user("tm", "Ticket Manager")
        self.req = make_user("req", "Requester")
        self.client.login(username="tm", password=PW)

    def payload(self, **over):
        data = {"title": "ERP login fails", "description": "Cannot sign in", "category": "", "new_category": "",
                "subcategory": "", "new_subcategory": "", "priority": "medium"}
        data.update(over)
        return data

    def post(self, **over):
        return self.client.post(reverse("tickets:ticket_create"), self.payload(**over))

    def test_new_category_and_subcategory_created_with_ticket(self):
        r = self.post(new_category="  ERP   System ", new_subcategory="Login problem")
        t = Ticket.objects.get()
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertEqual((t.category.name, t.category.parent, t.subcategory.name, t.subcategory.parent), ("ERP System", None, "Login problem", t.category))
        self.assertTrue(t.category.is_active and t.subcategory.is_active)
        created = logs(action="create", content_type__model="category")
        self.assertEqual(created.count(), 2)
        self.assertEqual(logs(action="create", object_id=str(t.subcategory_id), content_type__model="category").get().changes["parent"], [None, "ERP System"])
        self.assertEqual(created.first().actor, self.tm)

    def test_new_subcategory_under_existing_category(self):
        self.post(category=cat("Hardware").pk, new_subcategory="Printer")
        t = Ticket.objects.get()
        self.assertEqual((t.category, t.subcategory.name, t.subcategory.parent), (cat("Hardware"), "Printer", cat("Hardware")))
        self.assertEqual(Category.objects.filter(parent__isnull=True).count(), 6)  # no new top-level category

    def test_success_message_mentions_new_categories(self):
        r = self.client.post(reverse("tickets:ticket_create"), self.payload(new_category="Facilities"), follow=True)
        self.assertContains(r, "New category")
        self.assertContains(r, "Facilities")

    def test_existing_names_are_reused_case_insensitively(self):
        before = Category.objects.count()
        self.post(new_category="software ISSUE", new_subcategory="bug / ERROR")
        t = Ticket.objects.get()
        self.assertEqual((t.category, t.subcategory), (cat(), sub()))
        self.assertEqual(Category.objects.count(), before)
        self.assertEqual(logs(action="create", content_type__model="category").count(), 0)

    def test_inactive_existing_name_is_rejected(self):
        Category.objects.filter(pk=cat("Hardware").pk).update(is_active=False)
        r = self.post(new_category="hardware")
        self.assertContains(r, "already exists but is inactive")
        self.assertEqual(Ticket.objects.count(), 0)
        Category.objects.filter(pk=sub().pk).update(is_active=False)
        r = self.post(category=cat().pk, new_subcategory="Bug / error")
        self.assertContains(r, "already exists but is inactive")
        self.assertEqual(Ticket.objects.count(), 0)

    def test_invalid_combinations(self):
        cases = [
            (dict(), "Select a category or type a new one"),
            (dict(category=cat().pk, new_category="Other"), "not both"),
            (dict(category=cat().pk, subcategory=sub().pk, new_subcategory="X"), "not both"),
            (dict(new_category="Brand new", subcategory=sub().pk), "cannot belong to a new category"),
            (dict(new_subcategory="Orphan"), "Select a category or type a new one"),
        ]
        for over, message in cases:
            r = self.post(**over)
            self.assertContains(r, message, msg_prefix=str(over))
        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(logs(action="create", content_type__model="category").count(), 0)

    def test_category_creation_is_rolled_back_if_ticket_creation_fails(self):
        before = Category.objects.count()
        with mock.patch("apps.tickets.services.create_ticket", side_effect=ValidationError("Cannot create right now")):
            r = self.post(new_category="Ghost category")
        self.assertContains(r, "Cannot create right now")
        self.assertEqual(Category.objects.count(), before)
        self.assertEqual(logs(action="create", content_type__model="category").count(), 0)

    def test_form_fields_offered_only_to_users_who_may_add_categories(self):
        for user, expected in [("tm", True), ("req", False)]:
            self.client.login(username=user, password=PW)
            page = self.client.get(reverse("tickets:ticket_create"))
            self.assertEqual("new_category" in page.context["form"].fields, expected, user)
            self.assertEqual(page.context["form"].fields["category"].required, not expected, user)
        make_user("sup", "Support Staff")
        make_user("vm", "Vendor Manager")
        self.client.login(username="sup", password=PW)
        self.assertIn("new_category", self.client.get(reverse("tickets:ticket_create")).context["form"].fields)
        self.client.login(username="vm", password=PW)
        self.assertEqual(self.client.get(reverse("tickets:ticket_create")).status_code, 403)

    def test_requester_cannot_create_categories_by_posting_extra_fields(self):
        self.client.login(username="req", password=PW)
        before = Category.objects.count()
        r = self.post(new_category="Sneaky", category=cat().pk)
        self.assertEqual(Ticket.objects.get().category, cat())
        self.assertEqual(Category.objects.count(), before)
        r = self.post(new_category="Sneaky")  # no category chosen -> required
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Ticket.objects.count(), 1)

    def test_service_requires_permission(self):
        with self.assertRaises(PermissionDenied):
            services.ensure_categories(actor=self.req, new_category="Nope")
        with self.assertRaises(ValidationError):
            services.ensure_categories(actor=self.tm, new_subcategory="No parent")

    def test_manage_categories_link_on_form(self):
        self.assertContains(self.client.get(reverse("tickets:ticket_create")), "Manage categories")
        self.client.login(username="req", password=PW)
        self.assertNotContains(self.client.get(reverse("tickets:ticket_create")), "Manage categories")

    def test_new_category_while_editing_a_ticket(self):
        t = new_ticket(self.req, subcategory=sub())
        r = self.client.post(reverse("tickets:ticket_edit", args=[t.pk]), {
            "title": t.title, "description": t.description, "category": "", "new_category": "Telephony",
            "subcategory": "", "new_subcategory": "Handsets", "priority": "medium"})
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[t.pk]))
        t.refresh_from_db()
        self.assertEqual((t.category.name, t.subcategory.name), ("Telephony", "Handsets"))
        self.assertEqual({h.field for h in t.history.exclude(field="status")}, {"category", "subcategory"})
        self.assertEqual(logs(action="create", content_type__model="category").count(), 2)

    def test_edit_keeps_working_without_new_names(self):
        t = new_ticket(self.req)
        r = self.client.post(reverse("tickets:ticket_edit", args=[t.pk]), {
            "title": "Changed title", "description": t.description, "category": cat().pk, "new_category": "",
            "subcategory": "", "new_subcategory": "", "priority": "high"})
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[t.pk]))
        t.refresh_from_db()
        self.assertEqual((t.title, t.priority), ("Changed title", "high"))

    def test_subcategory_options_still_carry_parent_for_the_js_filter(self):
        self.assertContains(self.client.get(reverse("tickets:ticket_create")), "data-parent=")

    def test_new_categories_appear_in_management_page_and_are_editable(self):
        self.post(new_category="Facilities", new_subcategory="Lifts")
        page = self.client.get(reverse("tickets:category_list"))
        self.assertContains(page, "Facilities")
        self.assertContains(page, "Lifts")

    def test_support_staff_can_add_but_not_edit_categories(self):
        make_user("sup", "Support Staff")
        self.client.login(username="sup", password=PW)
        self.assertEqual(self.client.get(reverse("tickets:category_create")).status_code, 200)
        self.assertEqual(self.client.post(reverse("tickets:category_toggle_active", args=[cat().pk])).status_code, 403)


# =========================================================== (2) vendor users
class VendorUserRoleTests(TestCase):
    def codes(self):
        return set(Group.objects.get(name="Vendor User").permissions.values_list("content_type__app_label", "codename"))

    def test_role_exists_with_ticketing_permissions_only(self):
        self.assertEqual(self.codes(), {("tickets", c) for c in [
            "view_ticket", "change_ticket_status", "resolve_ticket", "add_ticketcomment",
            "view_ticketattachment", "add_ticketattachment",
            "add_ticket"]} | {("sla", "view_ticketsla")}  # add_ticket: tickets/0007, needs approval
                         | {("knowledge_base", "view_kbarticle"), ("knowledge_base", "add_kbvote")}  # + SLA panel (Phase 6), KB reading (Phase 8)
                         | {("knowledge_base", "add_kbarticle"), ("knowledge_base", "link_article")}  # KB drafts + links (kb/0004)
                         | {("incidents", "view_incident"), ("incidents", "view_incidentupdate"),
                            ("incidents", "add_incidentupdate")})  # view incidents and post updates (incidents/0003, 0004)

    def test_vendor_user_cannot_close_reopen_or_manage(self):
        codenames = {c for _, c in self.codes()}
        for forbidden in ["close_ticket", "reopen_ticket", "approve_ticket", "change_ticket", "assign_ticket", "view_all_tickets",
                          "view_internal_note", "add_internal_note", "create_ticket_for_others", "add_category", "change_category"]:
            self.assertNotIn(forbidden, codenames)

    def test_existing_roles_keep_their_behaviour(self):
        def perms(role):
            return set(Group.objects.get(name=role).permissions.values_list("codename", flat=True))
        for role in ["System Administrator", "Ticket Manager", "Support Staff"]:
            self.assertTrue({"change_ticket", "change_ticket_status", "close_ticket", "resolve_ticket", "reopen_ticket"} <= perms(role), role)
        self.assertTrue({"close_ticket", "resolve_ticket", "reopen_ticket"} <= perms("Requester"))
        self.assertFalse({"change_ticket_status"} & perms("Requester"))
        for role in ["Auditor", "Vendor Manager"]:
            self.assertFalse({"close_ticket", "resolve_ticket", "change_ticket_status"} & perms(role))

    def test_role_listed_on_roles_page(self):
        make_user("adm", "System Administrator")
        self.client.login(username="adm", password=PW)
        r = self.client.get(reverse("accounts:role_list"))
        self.assertContains(r, "Vendor User")
        self.assertContains(r, "cannot close or reopen")


class VendorUserAccountTests(TestCase):
    def setUp(self):
        self.admin = make_user("adm", "System Administrator")
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.vendor_role = Group.objects.get(name="Vendor User")
        self.client.login(username="adm", password=PW)

    def payload(self, **over):
        data = {"username": "acme.rahim", "first_name": "Rahim", "last_name": "Uddin", "email": "rahim@acme.test",
                "employee_id": "", "designation": "Support engineer", "phone": "", "department": "", "vendor": self.acme.pk,
                "is_active": "on", "password1": PW, "password2": PW, "roles": [self.vendor_role.pk]}
        data.update(over)
        return data

    def test_create_vendor_user(self):
        r = self.client.post(reverse("accounts:user_create"), self.payload())
        u = User.objects.get(username="acme.rahim")
        self.assertRedirects(r, reverse("accounts:user_detail", args=[u.pk]))
        self.assertEqual((u.vendor, u.is_vendor_user, list(u.groups.values_list("name", flat=True))), (self.acme, True, ["Vendor User"]))
        log = logs(action="create", object_id=str(u.pk), content_type__model="user").get()
        self.assertEqual(log.changes["vendor"], [None, "Acme Software"])
        self.assertEqual(log.changes["roles"], [None, ["Vendor User"]])
        detail = self.client.get(reverse("accounts:user_detail", args=[u.pk]))
        self.assertContains(detail, "Acme Software")
        self.assertContains(detail, "vendor user")

    def test_vendor_role_requires_vendor_and_vice_versa(self):
        r = self.client.post(reverse("accounts:user_create"), self.payload(vendor=""))
        self.assertContains(r, "must belong to a vendor organisation")
        r = self.client.post(reverse("accounts:user_create"), self.payload(roles=[Group.objects.get(name="Ticket Manager").pk]))
        self.assertContains(r, "can only have the")
        r = self.client.post(reverse("accounts:user_create"),
                             self.payload(roles=[self.vendor_role.pk, Group.objects.get(name="Auditor").pk]))
        self.assertContains(r, "can only have the")
        self.assertFalse(User.objects.filter(username="acme.rahim").exists())

    def test_inactive_vendor_not_offered(self):
        Vendor.objects.create(name="Dormant", status="inactive")
        form = self.client.get(reverse("accounts:user_create")).context["form"]
        self.assertEqual([v.name for v in form.fields["vendor"].queryset], ["Acme Software"])
        r = self.client.post(reverse("accounts:user_create"), self.payload(vendor=Vendor.objects.get(name="Dormant").pk))
        self.assertEqual(r.status_code, 200)

    def test_convert_between_internal_and_vendor_user(self):
        staff = make_user("sup", "Support Staff")
        base = {"first_name": "", "last_name": "", "email": "sup@example.test", "employee_id": "", "designation": "",
                "phone": "", "department": "", "is_active": "on"}
        url = reverse("accounts:user_update", args=[staff.pk])
        r = self.client.post(url, {**base, "vendor": self.acme.pk, "roles": [self.vendor_role.pk]})
        self.assertRedirects(r, reverse("accounts:user_detail", args=[staff.pk]))
        staff.refresh_from_db()
        self.assertEqual((staff.vendor, [g.name for g in staff.groups.all()]), (self.acme, ["Vendor User"]))
        self.assertEqual(logs(action="role_change", object_id=str(staff.pk)).get().changes["roles"], [["Support Staff"], ["Vendor User"]])
        # back to internal: clear vendor and switch role
        r = self.client.post(url, {**base, "vendor": "", "roles": [Group.objects.get(name="Support Staff").pk]})
        staff.refresh_from_db()
        self.assertIsNone(staff.vendor)

    def test_actor_without_role_permission_cannot_create_inconsistent_user(self):
        group = Group.objects.create(name="User creator")
        group.permissions.add(*Permission.objects.filter(codename__in=["add_user", "view_user", "view_department"]))
        make_user("creator").groups.add(group)
        self.client.login(username="creator", password=PW)
        page = self.client.get(reverse("accounts:user_create"))
        self.assertNotIn("roles", page.context["form"].fields)
        self.assertIn("vendor", page.context["form"].fields)
        r = self.client.post(reverse("accounts:user_create"), self.payload(roles=[]))
        self.assertEqual(r.status_code, 302)  # vendor without roles is fine; roles are assigned by an administrator
        self.assertEqual(User.objects.get(username="acme.rahim").groups.count(), 0)

    def test_user_list_shows_and_filters_by_vendor(self):
        other = Vendor.objects.create(name="Other Co", status="active")
        make_user("v1", "Vendor User", vendor=self.acme)
        make_user("v2", "Vendor User", vendor=other)
        make_user("plain", "Requester")
        r = self.client.get(reverse("accounts:user_list"))
        self.assertContains(r, "Acme Software")
        r = self.client.get(reverse("accounts:user_list"), {"vendor": self.acme.pk})
        self.assertEqual([u.username for u in r.context["users"]], ["v1"])
        r = self.client.get(reverse("accounts:user_list"), {"role": self.vendor_role.pk})
        self.assertEqual({u.username for u in r.context["users"]}, {"v1", "v2"})

    def test_vendor_with_users_cannot_be_deleted(self):
        make_user("v1", "Vendor User", vendor=self.acme)
        with self.assertRaises(ProtectedError):
            self.acme.delete()

    def test_admin_site_exposes_vendor_field(self):
        root = User.objects.create_superuser("root", "root@example.test", PW)
        self.client.login(username="root", password=PW)
        self.assertContains(self.client.get(reverse("admin:accounts_user_change", args=[root.pk])), "id_vendor")


class VendorUserTicketTests(MediaTestCase):
    def setUp(self):
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.other = Vendor.objects.create(name="Other Co", status="active")
        self.v1 = make_user("v1", "Vendor User", vendor=self.acme)
        self.v1b = make_user("v1b", "Vendor User", vendor=self.acme)
        self.v2 = make_user("v2", "Vendor User", vendor=self.other)
        self.tm = make_user("tm", "Ticket Manager")
        self.sup = make_user("sup", "Support Staff")
        self.req = make_user("req", "Requester")
        self.t_acme = new_ticket(self.req, title="For Acme")
        self.t_other = new_ticket(self.req, title="For Other")
        self.t_none = new_ticket(self.req, title="Unassigned")
        services.assign_ticket(ticket=self.t_acme, actor=self.tm, assignee=self.sup, vendor=self.acme)
        services.assign_ticket(ticket=self.t_other, actor=self.tm, assignee=self.sup, vendor=self.other)
        services.add_comment(ticket=self.t_acme, author=self.sup, body="Public update")
        services.add_comment(ticket=self.t_acme, author=self.sup, body="Internal only remark", is_internal=True)

    def login(self, name):
        self.client.login(username=name, password=PW)

    def titles(self, **params):
        return [t.title for t in self.client.get(reverse("tickets:ticket_list"), params).context["tickets"]]

    # ---- visibility
    def test_vendor_user_sees_only_tickets_of_own_vendor(self):
        self.login("v1")
        self.assertEqual(self.titles(), ["For Acme"])
        self.login("v1b")  # colleague of the same vendor sees the same
        self.assertEqual(self.titles(), ["For Acme"])
        self.login("v2")
        self.assertEqual(self.titles(), ["For Other"])
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[self.t_acme.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[self.t_none.pk])).status_code, 404)

    def test_visibility_follows_reassignment(self):
        self.login("v1")
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[self.t_acme.pk])).status_code, 200)
        services.assign_ticket(ticket=self.t_acme, actor=self.tm, assignee=self.sup, vendor=self.other)
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[self.t_acme.pk])).status_code, 404)
        services.assign_ticket(ticket=self.t_acme, actor=self.tm, assignee=self.sup, vendor=None)
        self.assertEqual(self.titles(), [])

    def test_view_all_permission_does_not_widen_vendor_scope(self):
        self.v1.user_permissions.add(Permission.objects.get(codename="view_all_tickets"))
        self.login("v1")
        self.assertEqual(self.titles(), ["For Acme"])
        self.assertEqual(self.client.get(reverse("tickets:ticket_detail", args=[self.t_other.pk])).status_code, 404)

    def test_filters_do_not_leak_other_vendors_or_staff(self):
        self.login("v1")
        form = self.client.get(reverse("tickets:ticket_list")).context["filter_form"]
        self.assertNotIn("vendor", form.fields)
        page = self.client.get(reverse("tickets:ticket_list")).content.decode()
        self.assertNotIn("Other Co", page)
        assignees = {label for _, label in form.fields["assignee"].choices}
        self.assertIn("sup", " ".join(assignees))
        extra = make_user("sup2", "Support Staff")
        services.assign_ticket(ticket=self.t_other, actor=self.tm, assignee=extra, vendor=self.other)
        form = self.client.get(reverse("tickets:ticket_list")).context["filter_form"]
        self.assertNotIn("sup2", " ".join(label for _, label in form.fields["assignee"].choices))
        # tampering with the vendor filter is ignored
        self.assertEqual(self.titles(vendor=self.other.pk), ["For Acme"])

    def test_scopes_and_sidebar_for_vendor_users(self):
        self.login("v1")
        r = self.client.get(reverse("tickets:ticket_list"))
        # "Assigned to me" since vendor users can be assigned tickets (tests/test_tickets_vendor_assignment.py)
        # + "My tickets" since vendor users may raise tickets (with approval, tests/test_tickets_vendor_approval.py)
        self.assertEqual([k for k, _, _ in r.context["scope_links"]], ["", "mine", "assigned", "open"])
        self.assertEqual(self.client.get(reverse("tickets:ticket_list"), {"scope": "unassigned"}).context["scope"], "")
        self.assertEqual(self.client.get(reverse("tickets:ticket_list"), {"scope": "approval"}).context["scope"], "")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn(reverse("tickets:ticket_list"), html)
        self.assertIn("scope=mine", html)
        self.assertIn(reverse("tickets:ticket_create"), html)
        self.assertNotIn(reverse("tickets:category_list"), html)
        self.assertNotIn(reverse("vendors:vendor_list"), html)
        self.assertNotIn(reverse("accounts:user_list"), html)

    def test_internal_notes_and_their_files_are_hidden(self):
        self.login("v1")
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.t_acme.pk]))
        self.assertContains(page, "Public update")
        self.assertNotContains(page, "Internal only remark")
        self.assertNotIn("is_internal", page.context["comment_form"].fields)
        self.client.post(reverse("tickets:ticket_comment", args=[self.t_acme.pk]), {"body": "Vendor says hi", "is_internal": "on"})
        self.assertFalse(TicketComment.objects.get(body="Vendor says hi").is_internal)

    # ---- what a vendor user may and may not do
    def test_vendor_user_can_comment_attach_and_update_progress(self):
        self.login("v1")
        url = reverse("tickets:ticket_comment", args=[self.t_acme.pk])
        up = SimpleUploadedFile("analysis.pdf", PDF)
        self.client.post(url, {"body": "Investigating", "file": up})
        c = TicketComment.objects.get(body="Investigating")
        self.assertEqual((c.author, c.attachments.get().original_name), (self.v1, "analysis.pdf"))
        for status in ["in_progress", "pending", "open"]:
            self.client.post(reverse("tickets:ticket_status", args=[self.t_acme.pk]), {"status": status})
            self.t_acme.refresh_from_db()
            self.assertEqual(self.t_acme.status, status)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.t_acme.pk]))
        self.assertContains(page, "analysis.pdf")
        self.assertEqual(self.client.get(reverse("tickets:attachment_download", args=[c.attachments.get().pk])).status_code, 200)

    def test_vendor_user_can_mark_resolved_but_never_close_or_reopen(self):
        self.login("v1")
        url = reverse("tickets:ticket_status", args=[self.t_acme.pk])
        choices = {v for v, _ in self.client.get(reverse("tickets:ticket_detail", args=[self.t_acme.pk])).context["status_form"].fields["status"].choices}
        self.assertEqual(choices, {"in_progress", "pending", "resolved"})  # ticket is already Open after assignment
        self.assertNotIn("closed", choices)
        self.client.post(url, {"status": "closed", "resolution": "Done by vendor"})
        self.t_acme.refresh_from_db()
        self.assertNotEqual(self.t_acme.status, S.CLOSED)
        self.client.post(url, {"status": "resolved"})  # resolution required
        self.t_acme.refresh_from_db()
        self.assertNotEqual(self.t_acme.status, S.RESOLVED)
        self.client.post(url, {"status": "resolved", "resolution": "Patch deployed to production"})
        self.t_acme.refresh_from_db()
        self.assertEqual((self.t_acme.status, self.t_acme.resolution), (S.RESOLVED, "Patch deployed to production"))
        # after resolving, a vendor user has nothing left to do: cannot close or reopen
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.t_acme.pk]))
        self.assertIsNone(page.context["status_form"])
        self.client.post(url, {"status": "closed"})
        self.client.post(url, {"status": "reopened", "reason": "oops"})
        self.t_acme.refresh_from_db()
        self.assertEqual(self.t_acme.status, S.RESOLVED)
        self.assertEqual(self.client.post(url, {"status": "closed"}).status_code, 403)

    def test_staff_closes_after_vendor_resolved(self):
        services.change_status(ticket=self.t_acme, actor=self.v1, new_status=S.RESOLVED, resolution="Fixed by vendor")
        self.login("tm")
        self.client.post(reverse("tickets:ticket_status", args=[self.t_acme.pk]), {"status": "closed"})
        self.t_acme.refresh_from_db()
        self.assertEqual(self.t_acme.status, S.CLOSED)
        self.assertEqual(self.t_acme.history.filter(field="status", actor_username="v1").count(), 1)

    def test_vendor_user_blocked_from_everything_else(self):
        self.login("v1")
        t = self.t_acme.pk
        self.assertEqual(self.client.get(reverse("tickets:ticket_create")).status_code, 200)  # with approval since tickets/0007
        self.assertEqual(self.client.get(reverse("tickets:ticket_edit", args=[t])).status_code, 403)
        for action in ["ticket_assign", "ticket_take"]:
            self.assertEqual(self.client.post(reverse(f"tickets:{action}", args=[t])).status_code, 403, action)
        for url in [reverse("tickets:category_list"), reverse("tickets:category_create"), reverse("vendors:vendor_list"),
                    reverse("vendors:contract_list"), reverse("accounts:user_list"), reverse("accounts:department_list"),
                    reverse("accounts:role_list"), reverse("audit_logs:log_list"), reverse("audit_logs:login_list")]:
            self.assertEqual(self.client.get(url).status_code, 403, url)
        page = self.client.get(reverse("tickets:ticket_detail", args=[t]))
        self.assertNotIn("assign_form", page.context)
        self.assertFalse(page.context["can_take"])
        self.assertFalse(page.context["can_edit"])
        self.assertNotContains(page, "Save assignment")

    def test_closed_ticket_is_read_only_for_vendor_users(self):
        services.change_status(ticket=self.t_acme, actor=self.tm, new_status=S.CLOSED, resolution="Done")
        self.login("v1")
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.t_acme.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertIsNone(page.context["status_form"])
        self.assertNotIn("comment_form", page.context)

    def test_vendor_users_are_assignable_but_never_requesters(self):
        # Changed on request: vendor users can be assigned tickets (the ticket then belongs to their vendor);
        # they still cannot be chosen as requester. Full rules: tests/test_tickets_vendor_assignment.py.
        self.assertTrue({"v1", "v1b", "v2"} <= set(services.assignable_users(self.tm).values_list("username", flat=True)))
        self.login("sup")
        form = self.client.get(reverse("tickets:ticket_create")).context["form"]
        self.assertFalse(form.fields["requester"].queryset.filter(username__startswith="v").exists())
        services.assign_ticket(ticket=self.t_none, actor=self.tm, assignee=self.v1, vendor=None)
        self.t_none.refresh_from_db()
        self.assertEqual((self.t_none.assignee, self.t_none.vendor), (self.v1, self.acme))
        with self.assertRaises(ValidationError):  # the vendor must be the vendor user's own
            services.assign_ticket(ticket=self.t_other, actor=self.tm, assignee=self.v1, vendor=self.other)

    def test_actions_are_audited_with_the_vendor_user_as_actor(self):
        services.change_status(ticket=self.t_acme, actor=self.v1, new_status=S.IN_PROGRESS)
        services.add_comment(ticket=self.t_acme, author=self.v1, body="x")
        self.assertEqual(logs(actor=self.v1, object_id=str(self.t_acme.pk)).count(), 2)

    def test_vendor_manager_and_other_roles_unaffected(self):
        self.login("sup")
        self.assertEqual(len(self.titles()), 3)
        self.client.post(reverse("tickets:ticket_status", args=[self.t_none.pk]), {"status": "closed", "resolution": "dup"})
        self.t_none.refresh_from_db()
        self.assertEqual(self.t_none.status, S.CLOSED)
        self.login("req")
        self.assertEqual(len(self.titles()), 3)  # requester of all three


class VendorUserEndToEndTests(MediaTestCase):
    def test_full_flow_create_account_then_work_ticket(self):
        make_user("adm", "System Administrator")
        tm = make_user("tm", "Ticket Manager")
        acme = Vendor.objects.create(name="Acme Software", status="active")
        self.client.login(username="adm", password=PW)
        self.client.post(reverse("accounts:user_create"), {
            "username": "acme.user", "first_name": "A", "last_name": "User", "email": "a@acme.test", "employee_id": "",
            "designation": "", "phone": "", "department": "", "vendor": acme.pk, "is_active": "on",
            "password1": PW, "password2": PW, "roles": [Group.objects.get(name="Vendor User").pk]})
        req = make_user("req", "Requester")
        t = new_ticket(req)
        self.client.login(username="tm", password=PW)
        self.client.post(reverse("tickets:ticket_assign", args=[t.pk]), {"assignee": tm.pk, "vendor": acme.pk})
        client = self.client_class()
        self.assertTrue(client.login(username="acme.user", password=PW))
        # the administrator knows the first password, so an own one comes first (audit SEC-015, Dec 2026)
        client.post(reverse("accounts:password_change"), {"old_password": PW, "new_password1": PW + "own", "new_password2": PW + "own"})
        r = client.get(reverse("tickets:ticket_list"))
        self.assertEqual([x.number for x in r.context["tickets"]], [t.number])
        client.post(reverse("tickets:ticket_comment", args=[t.pk]), {"body": "We are on it"})
        client.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "resolved", "resolution": "Hotfix applied"})
        t.refresh_from_db()
        self.assertEqual(t.status, S.RESOLVED)
        client.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "closed"})
        t.refresh_from_db()
        self.assertEqual(t.status, S.RESOLVED)  # still resolved: vendor cannot close
