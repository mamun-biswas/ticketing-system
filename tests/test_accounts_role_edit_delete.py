"""Edit and delete custom roles (owner change, Dec 2026).

Analysis - what deleting a role did to its users: Django removes the role from every member silently (the
many-to-many rows cascade). They lose its permissions at once, a member with no other role can still sign in but do
almost nothing, open tickets/incidents stay assigned to them, and nothing was written to the audit log for the
users. Fix: the Delete page lists the members (other roles, open assigned work), offers to move them to another
role, otherwise requires an explicit confirmation; every member's role change and the deleted role are audited;
default roles cannot be edited or deleted; nobody can delete a role they have, or edit away their own right to edit.
Data migration accounts 0007 gives System Administrator `auth.change_group` and `auth.delete_group`.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.accounts import services
from apps.accounts.roles import DEFAULT_ROLE_NAMES
from apps.audit_logs.models import AuditAction, AuditLog
from apps.tickets.models import Category, Ticket

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def perm(full):
    app_label, codename = full.split(".")
    return Permission.objects.get(content_type__app_label=app_label, codename=codename)


def make_user(username, *roles):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW)
    for role in roles:
        user.groups.add(role if isinstance(role, Group) else Group.objects.get(name=role))
    return user


class RoleSetup(TestCase):
    def setUp(self):
        self.admin = make_user("adm", "System Administrator")
        self.role = Group.objects.create(name="Helpdesk Lead")
        self.role.permissions.set([perm("tickets.view_ticket"), perm("knowledge_base.view_kbarticle")])
        self.client.force_login(self.admin)

    def edit_url(self, role=None):
        return reverse("accounts:role_update", args=[(role or self.role).pk])

    def delete_url(self, role=None):
        return reverse("accounts:role_delete", args=[(role or self.role).pk])


class PermissionMigrationTests(TestCase):
    def test_system_administrator_may_edit_and_delete_roles(self):
        sa = Group.objects.get(name="System Administrator")
        for codename in ("add_group", "change_group", "delete_group", "view_group"):
            self.assertTrue(sa.permissions.filter(content_type__app_label="auth", codename=codename).exists())
        for name in DEFAULT_ROLE_NAMES:
            if name != "System Administrator":
                self.assertFalse(Group.objects.get(name=name).permissions.filter(
                    content_type__app_label="auth", codename__in=["change_group", "delete_group"]).exists(), name)


class EditRoleTests(RoleSetup):
    def test_detail_page_buttons(self):
        r = self.client.get(reverse("accounts:role_detail", args=[self.role.pk]))
        self.assertContains(r, self.edit_url())
        self.assertContains(r, self.delete_url())
        default = Group.objects.get(name="Support Staff")
        r = self.client.get(reverse("accounts:role_detail", args=[default.pk]))
        self.assertNotContains(r, self.edit_url(default))
        self.assertNotContains(r, self.delete_url(default))
        self.assertContains(r, "Default role")

    def test_form_is_prefilled(self):
        r = self.client.get(self.edit_url())
        self.assertContains(r, 'value="Helpdesk Lead"')
        self.assertRegex(r.content.decode(), rf'value="{perm("tickets.view_ticket").pk}"[^>]*checked')
        self.assertContains(r, '<b class="tv-num" data-perm-total>2</b>')
        self.assertContains(r, "Save changes")

    def test_rename_and_change_permissions(self):
        r = self.client.post(self.edit_url(), {"name": "Helpdesk Supervisor",
                                               "permissions": [perm("tickets.view_ticket").pk, perm("incidents.view_incident").pk]})
        self.assertRedirects(r, reverse("accounts:role_detail", args=[self.role.pk]))
        self.role.refresh_from_db()
        self.assertEqual(self.role.name, "Helpdesk Supervisor")
        self.assertEqual(set(self.role.permissions.all()), {perm("tickets.view_ticket"), perm("incidents.view_incident")})
        rename = AuditLog.objects.get(action=AuditAction.UPDATE, object_id=str(self.role.pk))
        self.assertEqual(rename.changes["name"], ["Helpdesk Lead", "Helpdesk Supervisor"])
        change = AuditLog.objects.get(action=AuditAction.PERMISSION_CHANGE, object_id=str(self.role.pk))
        self.assertEqual(change.changes["added"], [None, "incidents.view_incident"])
        self.assertEqual(change.changes["removed"], ["knowledge_base.view_kbarticle", None])

    def test_members_get_the_new_permissions_at_once(self):
        member = make_user("rita", self.role)
        self.assertFalse(User.objects.get(pk=member.pk).has_perm("reports.view_ticket_reports"))
        self.client.post(self.edit_url(), {"name": "Helpdesk Lead",
                                           "permissions": [perm("tickets.view_ticket").pk, perm("reports.view_ticket_reports").pk]})
        self.assertTrue(User.objects.get(pk=member.pk).has_perm("reports.view_ticket_reports"))

    def test_no_change_writes_no_audit(self):
        self.client.post(self.edit_url(), {"name": "Helpdesk Lead", "permissions": [
            perm("tickets.view_ticket").pk, perm("knowledge_base.view_kbarticle").pk]})
        self.assertFalse(AuditLog.objects.filter(object_id=str(self.role.pk)).exists())

    def test_validation(self):
        r = self.client.post(self.edit_url(), {"name": "auditor", "permissions": [perm("tickets.view_ticket").pk]})
        self.assertContains(r, "A role with this name already exists.")
        r = self.client.post(self.edit_url(), {"name": "Helpdesk Lead", "permissions": []})
        self.assertContains(r, "Select at least one permission.")
        r = self.client.post(self.edit_url(), {"name": "HELPDESK lead", "permissions": [perm("tickets.view_ticket").pk]})
        self.assertEqual(r.status_code, 302)  # its own name, other capitals: allowed

    def test_default_roles_cannot_be_edited_or_deleted(self):
        for name in DEFAULT_ROLE_NAMES:
            role = Group.objects.get(name=name)
            before = set(role.permissions.all())
            for url in (self.edit_url(role), self.delete_url(role)):
                r = self.client.post(url, {"name": "Changed", "permissions": [perm("tickets.view_ticket").pk], "confirm": "on"})
                self.assertRedirects(r, reverse("accounts:role_detail", args=[role.pk]), msg_prefix=name)
            role.refresh_from_db()
            self.assertEqual(role.name, name)
            self.assertEqual(set(role.permissions.all()), before)
        with self.assertRaises(PermissionDenied):
            services.update_role(actor=self.admin, role=Group.objects.get(name="Auditor"), name="Auditor",
                                 permissions=[perm("tickets.view_ticket")])
        with self.assertRaises(PermissionDenied):
            services.delete_role(actor=self.admin, role=Group.objects.get(name="Auditor"))

    def test_other_roles_cannot_edit_or_delete(self):
        for name in DEFAULT_ROLE_NAMES:
            if name in ("System Administrator", "Vendor User"):
                continue
            self.client.force_login(make_user(f"x{name[:4].lower()}", name))
            for url in (self.edit_url(), self.delete_url()):
                self.assertEqual(self.client.get(url).status_code, 403, name)
                self.assertEqual(self.client.post(url, {"confirm": "on"}).status_code, 403, name)
        self.assertTrue(Group.objects.filter(pk=self.role.pk).exists())
        self.client.logout()
        self.assertEqual(self.client.get(self.edit_url()).status_code, 302)

    def test_unknown_role_is_404(self):
        self.assertEqual(self.client.get(reverse("accounts:role_update", args=[99999])).status_code, 404)

    def test_permissions_the_editor_lacks_are_kept(self):
        maker = Group.objects.create(name="Role editors")
        maker.permissions.set([perm("auth.view_group"), perm("auth.change_group"), perm("tickets.view_ticket")])
        editor = make_user("ed", maker)
        self.client.force_login(editor)
        r = self.client.get(self.edit_url())
        self.assertContains(r, "Kept as they are (1)")
        self.assertContains(r, "Knowledge base: Can view kb article")
        r = self.client.post(self.edit_url(), {"name": "Helpdesk Lead", "permissions": []})  # untick what they can
        self.assertEqual(r.status_code, 302)
        self.assertEqual(set(self.role.permissions.all()), {perm("knowledge_base.view_kbarticle")})
        r = self.client.post(self.edit_url(), {"name": "Helpdesk Lead", "permissions": [perm("accounts.add_user").pk]})
        self.assertContains(r, "is not one of the available choices")  # cannot add what they lack

    def test_cannot_edit_away_own_right_to_edit(self):
        maker = Group.objects.create(name="Role editors")
        maker.permissions.set([perm("auth.view_group"), perm("auth.change_group")])
        editor = make_user("ed", maker)
        self.client.force_login(editor)
        r = self.client.post(self.edit_url(maker), {"name": "Role editors", "permissions": [perm("auth.view_group").pk]})
        self.assertContains(r, "You would lose the permission to edit roles.")
        self.assertIn(perm("auth.change_group"), maker.permissions.all())


class DeleteRoleTests(RoleSetup):
    def setUp(self):
        super().setUp()
        self.only = make_user("only", self.role)                    # no other role
        self.both = make_user("both", self.role, "Requester")       # keeps Requester
        cat = Category.objects.create(name="Example")
        Ticket.objects.create(title="Example", description="x", requester=self.both, category=cat,
                              assignee=self.only, status=Ticket.Status.IN_PROGRESS)

    def test_page_shows_who_is_affected(self):
        r = self.client.get(self.delete_url())
        self.assertContains(r, "<b>2 users</b> have this role")
        self.assertContains(r, "<b>1</b> has no other role")
        self.assertContains(r, "No other role")
        self.assertContains(r, "Open work assigned to them (<b>1</b>)")
        self.assertContains(r, 'name="replacement"')
        self.assertNotContains(r, f'<option value="{Group.objects.get(name="Vendor User").pk}"')
        self.assertNotContains(r, f'<option value="{self.role.pk}"')

    def test_confirmation_required_without_replacement(self):
        r = self.client.post(self.delete_url(), {})
        self.assertContains(r, "Tick this box, or choose a role for the members.")
        self.assertTrue(Group.objects.filter(pk=self.role.pk).exists())

    def test_delete_with_confirmation(self):
        r = self.client.post(self.delete_url(), {"confirm": "on"}, follow=True)
        self.assertRedirects(r, reverse("accounts:role_list"))
        self.assertFalse(Group.objects.filter(pk=self.role.pk).exists())
        self.assertContains(r, "2 users lost this role.")
        self.assertContains(r, "Without any role now (they can sign in but do almost nothing): only.")
        self.assertEqual(list(self.only.groups.all()), [])
        self.assertEqual(list(self.both.groups.values_list("name", flat=True)), ["Requester"])
        self.assertFalse(User.objects.get(pk=self.only.pk).has_perm("tickets.view_ticket"))
        self.assertTrue(User.objects.get(pk=self.only.pk).is_active)  # account kept, history intact
        entries = AuditLog.objects.filter(action=AuditAction.ROLE_CHANGE).order_by("object_repr")
        self.assertEqual([(e.object_repr, e.changes["roles"]) for e in entries],
                         [("both", ["Helpdesk Lead, Requester", "Requester"]), ("only", ["Helpdesk Lead", "(none)"])])
        deleted = AuditLog.objects.get(action=AuditAction.DELETE, object_repr="Helpdesk Lead")
        self.assertEqual(deleted.changes["members"], ["both, only", None])
        self.assertIn("tickets.view_ticket", deleted.changes["permissions"][0])
        self.assertEqual(deleted.changes["moved_to"], [None, "(no replacement)"])

    def test_delete_and_move_members(self):
        target = Group.objects.get(name="Support Staff")
        r = self.client.post(self.delete_url(), {"replacement": target.pk}, follow=True)
        self.assertContains(r, "2 users now have the role “Support Staff” instead.")
        self.assertNotContains(r, "Without any role now")
        self.assertEqual(list(self.only.groups.values_list("name", flat=True)), ["Support Staff"])
        self.assertEqual(sorted(self.both.groups.values_list("name", flat=True)), ["Requester", "Support Staff"])
        self.assertEqual(AuditLog.objects.get(action=AuditAction.DELETE).changes["moved_to"], [None, "Support Staff"])

    def test_replacement_cannot_be_vendor_user_or_itself(self):
        for bad in (Group.objects.get(name="Vendor User"), self.role):
            r = self.client.post(self.delete_url(), {"replacement": bad.pk})
            self.assertContains(r, "Select a valid choice.")
        with self.assertRaises(ValidationError):
            services.delete_role(actor=self.admin, role=self.role, replacement=Group.objects.get(name="Vendor User"))
        self.assertTrue(Group.objects.filter(pk=self.role.pk).exists())

    def test_role_without_members(self):
        empty = Group.objects.create(name="Unused role")
        r = self.client.get(self.delete_url(empty))
        self.assertContains(r, "No users have this role.")
        self.assertNotContains(r, 'name="confirm"')
        self.assertRedirects(self.client.post(self.delete_url(empty), {}), reverse("accounts:role_list"))
        self.assertFalse(Group.objects.filter(pk=empty.pk).exists())

    def test_cannot_delete_own_role(self):
        deleters = Group.objects.create(name="Role deleters")
        deleters.permissions.set([perm("auth.view_group"), perm("auth.delete_group")])
        user = make_user("del", deleters)
        self.client.force_login(user)
        r = self.client.post(self.delete_url(deleters), {"confirm": "on"})
        self.assertContains(r, "You cannot delete a role you have yourself.")
        self.assertTrue(Group.objects.filter(pk=deleters.pk).exists())

    def test_without_assign_permission_no_replacement_choice(self):
        deleters = Group.objects.create(name="Role deleters")
        deleters.permissions.set([perm("auth.view_group"), perm("auth.delete_group")])
        self.client.force_login(make_user("del", deleters))
        r = self.client.get(self.delete_url())
        self.assertNotContains(r, 'name="replacement"')
        self.assertContains(r, 'name="confirm"')
        with self.assertRaises(PermissionDenied):
            services.delete_role(actor=User.objects.get(username="del"), role=self.role,
                                 replacement=Group.objects.get(name="Support Staff"))
