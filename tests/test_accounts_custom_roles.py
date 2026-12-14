"""Custom roles (owner change, Dec 2026): Administration -> Roles -> New role.

A role has a name and one or more permissions chosen from lists grouped by module. Offered permissions are the
ones the application uses (held by a default role) in the project's modules, and only those the creator holds
(no privilege escalation). Data migration accounts 0006 gives System Administrator `auth.add_group`.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.accounts import services
from apps.accounts.roles import DEFAULT_ROLE_NAMES, ROLE_PERMISSION_MODULES
from apps.audit_logs.models import AuditAction, AuditLog
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def perm(full):
    app_label, codename = full.split(".")
    return Permission.objects.get(content_type__app_label=app_label, codename=codename)


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


class CustomRoleTests(TestCase):
    def setUp(self):
        self.admin = make_user("adm", "System Administrator")
        self.url = reverse("accounts:role_create")

    def post(self, name, perms, user=None):
        self.client.force_login(user or self.admin)
        return self.client.post(self.url, {"name": name, "permissions": [p.pk for p in perms]})

    # ---- who may create roles
    def test_only_system_administrator_has_the_permission(self):
        self.assertTrue(Group.objects.get(name="System Administrator").permissions.filter(
            content_type__app_label="auth", codename="add_group").exists())
        for role in DEFAULT_ROLE_NAMES:
            if role != "System Administrator":
                user = make_user(f"u{len(role)}{role[:3].lower()}", role,
                                 vendor=Vendor.objects.create(name=f"V {role}", status="active")
                                 if role == "Vendor User" else None)
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.url).status_code, 403, role)
                self.assertEqual(self.client.post(self.url, {"name": "X role"}).status_code, 403, role)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)  # to sign-in

    def test_role_list_shows_new_role_button_only_to_creators(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("accounts:role_list")), self.url)
        self.client.force_login(make_user("aud", "Auditor"))
        r = self.client.get(reverse("accounts:role_list"))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, self.url)

    # ---- the form
    def test_form_lists_permissions_grouped_by_module(self):
        self.client.force_login(self.admin)
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        names = [label for label in ("Tickets", "Service levels (SLA)", "Incidents", "Knowledge base",
                                     "Vendors &amp; contracts", "Reports", "Users &amp; departments", "Roles",
                                     "Audit log", "Operations (jobs, system status)")]
        positions = [html.index(f'<span class="tv-perm-module-name">{n}</span>') for n in names]
        self.assertEqual(positions, sorted(positions))  # module order
        self.assertContains(r, "Can approve or reject tickets raised by vendor users")
        self.assertContains(r, "Can create custom roles")
        self.assertContains(r, "data-perm-all")
        self.assertContains(r, "data-perm-total")
        self.assertNotContains(r, "Can delete ticket")  # unused Django default
        self.assertNotContains(r, "Can add permission")  # Django internals

    def test_offered_permissions(self):
        offered = set(services.assignable_permissions(self.admin))
        used = set(Permission.objects.filter(group__name__in=DEFAULT_ROLE_NAMES,
                                             content_type__app_label__in=ROLE_PERMISSION_MODULES))
        self.assertEqual(offered, used)  # the System Administrator holds every permission the system uses
        labels = {p.content_type.app_label for p in offered}
        self.assertFalse(labels & {"admin", "contenttypes", "sessions"})
        self.assertNotIn(perm("auth.change_permission"), offered)
        self.assertNotIn(perm("tickets.delete_ticket"), offered)

    def test_creator_cannot_grant_permissions_they_lack(self):
        limited = Group.objects.create(name="Role makers")
        limited.permissions.set([perm("auth.add_group"), perm("auth.view_group"), perm("tickets.view_ticket")])
        maker = make_user("maker")
        maker.groups.add(limited)
        offered = set(services.assignable_permissions(maker))
        self.assertEqual(offered, {perm("auth.add_group"), perm("auth.view_group"), perm("tickets.view_ticket")})
        r = self.post("Escalated", [perm("tickets.view_ticket"), perm("accounts.add_user")], user=maker)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "is not one of the available choices")
        self.assertFalse(Group.objects.filter(name="Escalated").exists())
        with self.assertRaises(ValidationError):
            services.create_role(actor=maker, name="Escalated", permissions=[perm("accounts.add_user")])

    def test_superuser_gets_the_same_catalogue(self):
        root = User.objects.create_superuser("root", email="root@example.test", password=PW)
        self.assertEqual(set(services.assignable_permissions(root)), set(services.assignable_permissions(self.admin)))

    # ---- creating
    def test_create_role(self):
        chosen = [perm("tickets.view_ticket"), perm("tickets.add_ticketcomment"), perm("knowledge_base.view_kbarticle")]
        r = self.post("  Helpdesk   Lead ", chosen)
        role = Group.objects.get(name="Helpdesk Lead")  # spaces tidied
        self.assertRedirects(r, reverse("accounts:role_detail", args=[role.pk]))
        self.assertEqual(set(role.permissions.all()), set(chosen))
        page = self.client.get(reverse("accounts:role_detail", args=[role.pk]))
        self.assertContains(page, "Helpdesk Lead")
        self.assertContains(page, "Custom role.")
        self.assertContains(page, "Can view ticket")
        entry = AuditLog.objects.get(action=AuditAction.CREATE, object_repr="Helpdesk Lead")
        self.assertEqual(entry.actor, self.admin)
        self.assertEqual(entry.changes["name"], [None, "Helpdesk Lead"])
        self.assertIn("tickets.view_ticket", entry.changes["permissions"][1])

    def test_validation(self):
        r = self.post("", [])
        self.assertContains(r, "This field is required.")
        self.assertContains(r, "Select at least one permission.")
        r = self.post("ab", [perm("tickets.view_ticket")])
        self.assertContains(r, "Enter at least 3 characters.")
        for taken in ("Auditor", "support staff", "VENDOR USER"):
            r = self.post(taken, [perm("tickets.view_ticket")])
            self.assertContains(r, "A role with this name already exists.", msg_prefix=taken)
        r = self.post("x" * 81, [perm("tickets.view_ticket")])
        self.assertContains(r, "Ensure this value has at most 80 characters")
        self.assertEqual(self.post("Valid name", [perm("tickets.view_ticket")]).status_code, 302)
        self.assertEqual(self.post("valid NAME", [perm("tickets.view_ticket")]).status_code, 200)  # case-insensitive
        self.assertEqual(Group.objects.filter(name__iexact="valid name").count(), 1)

    def test_service_refuses_without_permission(self):
        with self.assertRaises(PermissionDenied):
            services.create_role(actor=make_user("req", "Requester"), name="Sneaky",
                                 permissions=[perm("tickets.view_ticket")])

    def test_selected_permissions_stay_checked_after_an_error(self):
        r = self.post("ab", [perm("tickets.view_ticket")])
        self.assertContains(r, f'value="{perm("tickets.view_ticket").pk}"')
        self.assertContains(r, '<b class="tv-num" data-perm-total>1</b>')
        self.assertRegex(r.content.decode(), rf'value="{perm("tickets.view_ticket").pk}"[^>]*checked')

    # ---- using the new role
    def test_custom_role_works_for_users(self):
        self.post("Report Reader", [perm("reports.view_ticket_reports")])
        role = Group.objects.get(name="Report Reader")
        staff = make_user("rita")
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse("reports:index")).status_code, 403)
        # assign from the user form like any role
        self.client.force_login(self.admin)
        form = self.client.get(reverse("accounts:user_update", args=[staff.pk]))
        self.assertContains(form, "Report Reader")
        staff.groups.add(role)
        staff = User.objects.get(pk=staff.pk)
        self.assertTrue(staff.has_perm("reports.view_ticket_reports"))
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse("reports:index")).status_code, 200)

    def test_vendor_users_still_cannot_get_custom_roles(self):
        self.post("Helpdesk Lead", [perm("tickets.view_ticket")])
        vendor = Vendor.objects.create(name="Acme Software", status="active")
        self.client.force_login(self.admin)
        r = self.client.post(reverse("accounts:user_create"), {
            "username": "vx", "first_name": "Vik", "last_name": "Example", "email": "vx@example.test",
            "vendor": vendor.pk, "is_active": "on", "password1": "Qz7#mRkw", "password2": "Qz7#mRkw",
            "roles": [Group.objects.get(name="Helpdesk Lead").pk]})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Vendor users can only have the")
