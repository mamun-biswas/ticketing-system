from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from apps.accounts import services
from apps.accounts.models import Department

User = get_user_model()
PW = "Str0ng-Test-Pass!"
ROLE_NAMES = ["System Administrator", "Ticket Manager", "Support Staff", "Vendor Manager", "Requester", "Auditor"]


def make_user(username, role=None, **kwargs):
    kwargs.setdefault("email", f"{username}@example.test")
    user = User.objects.create_user(username, password=PW, **kwargs)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


class RolesMigrationTests(TestCase):
    def test_default_roles_exist(self):
        for name in ROLE_NAMES:
            self.assertTrue(Group.objects.filter(name=name).exists(), name)

    def test_admin_role_permissions(self):
        perms = set(Group.objects.get(name="System Administrator").permissions.values_list("codename", flat=True))
        for code in ["view_user", "add_user", "change_user", "assign_user_roles", "reset_user_password",
                     "view_department", "add_department", "change_department", "view_group"]:
            self.assertIn(code, perms)
        self.assertNotIn("delete_user", perms)

    def test_requester_has_no_user_management(self):
        perms = set(Group.objects.get(name="Requester").permissions.values_list("codename", flat=True))
        self.assertNotIn("view_user", perms)
        self.assertNotIn("add_user", perms)


class ModelTests(TestCase):
    def test_department_cycle_rejected(self):
        a = Department.objects.create(name="A", code="A")
        b = Department.objects.create(name="B", code="B", parent=a)
        a.parent = b
        with self.assertRaises(ValidationError):
            a.full_clean()
        a.parent = a
        with self.assertRaises(ValidationError):
            a.full_clean()

    def test_department_name_case_insensitive_unique(self):
        Department.objects.create(name="Finance", code="FIN")
        d = Department(name="finance", code="FIN2")
        with self.assertRaises(ValidationError):
            d.full_clean()

    def test_department_code_uppercased_and_path(self):
        a = Department.objects.create(name="IT", code="it")
        b = Department(name="Software", code=" sw ", parent=a)
        b.full_clean()
        b.save()
        self.assertEqual(b.code, "SW")
        self.assertEqual(b.full_path, "IT / Software")

    def test_email_unique_case_insensitive_but_blank_allowed(self):
        make_user("u1", email="Same@Example.test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("u2", email="same@example.test")
        make_user("u3", email="")
        make_user("u4", email="")

    def test_blank_employee_ids_do_not_clash(self):
        make_user("e1")
        make_user("e2")
        make_user("e3", employee_id="E-1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_user("e4", employee_id="E-1")


class ServiceTests(TestCase):
    def test_cannot_deactivate_self(self):
        u = make_user("self")
        with self.assertRaises(ValidationError):
            services.set_user_active(actor=u, target=u, active=False)

    def test_non_superuser_cannot_touch_superuser(self):
        admin = make_user("adm", "System Administrator")
        root = User.objects.create_superuser("root", "root@example.test", PW)
        with self.assertRaises(PermissionDenied):
            services.set_user_active(actor=admin, target=root, active=False)
        self.assertNotIn(root, services.visible_users(admin))
        self.assertIn(root, services.visible_users(root))


class AccessControlTests(TestCase):
    def test_anonymous_redirected_to_login(self):
        for name in ["accounts:user_list", "accounts:user_create", "accounts:department_list",
                     "accounts:role_list", "accounts:profile", "accounts:password_change"]:
            r = self.client.get(reverse(name))
            self.assertEqual(r.status_code, 302, name)
            self.assertIn(reverse("accounts:login"), r["Location"])

    def test_requester_gets_403_on_admin_pages(self):
        make_user("req", "Requester")
        self.client.login(username="req", password=PW)
        for name in ["accounts:user_list", "accounts:user_create", "accounts:role_list"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 403, name)
        r = self.client.get(reverse("accounts:user_list"))
        self.assertContains(r, "Access denied", status_code=403)

    def test_requester_cannot_view_or_create_departments(self):
        # Since accounts/0005 (review L4) the Requester role no longer sees the department list.
        make_user("req", "Requester")
        self.client.login(username="req", password=PW)
        self.assertEqual(self.client.get(reverse("accounts:department_list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("accounts:department_create")).status_code, 403)

    def test_support_staff_can_view_department_list_but_not_create(self):
        make_user("staff", "Support Staff")
        self.client.login(username="staff", password=PW)
        self.assertEqual(self.client.get(reverse("accounts:department_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("accounts:department_create")).status_code, 403)

    def test_auditor_read_only(self):
        target = make_user("t1")
        make_user("aud", "Auditor")
        self.client.login(username="aud", password=PW)
        self.assertEqual(self.client.get(reverse("accounts:user_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("accounts:user_detail", args=[target.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("accounts:user_update", args=[target.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("accounts:user_toggle_active", args=[target.pk])).status_code, 403)

    def test_sidebar_entries_follow_permissions(self):
        make_user("req", "Requester")
        self.client.login(username="req", password=PW)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertNotIn(reverse("accounts:user_list"), html)
        self.assertNotIn(reverse("accounts:role_list"), html)
        make_user("adm", "System Administrator")
        self.client.login(username="adm", password=PW)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        for name in ["accounts:user_list", "accounts:department_list", "accounts:role_list"]:
            self.assertIn(reverse(name), html)

    def test_toggle_requires_post(self):
        make_user("adm", "System Administrator")
        t = make_user("t1")
        self.client.login(username="adm", password=PW)
        self.assertEqual(self.client.get(reverse("accounts:user_toggle_active", args=[t.pk])).status_code, 405)

    def test_superuser_hidden_from_admin_role(self):
        root = User.objects.create_superuser("root", "root@example.test", PW)
        make_user("adm", "System Administrator")
        self.client.login(username="adm", password=PW)
        self.assertEqual(self.client.get(reverse("accounts:user_detail", args=[root.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("accounts:user_update", args=[root.pk])).status_code, 404)
        self.assertNotContains(self.client.get(reverse("accounts:user_list")), "root@example.test")


class UserManagementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("adm", "System Administrator")
        cls.dept = Department.objects.create(name="Finance", code="FIN")

    def setUp(self):
        self.client.login(username="adm", password=PW)

    def _payload(self, **over):
        data = {"username": "newbie", "first_name": "New", "last_name": "Person", "email": "newbie@example.test",
                "employee_id": "E100", "designation": "Analyst", "phone": "+880 1700 000000",
                "department": self.dept.pk, "is_active": "on", "password1": PW, "password2": PW,
                "roles": [Group.objects.get(name="Support Staff").pk]}
        data.update(over)
        return data

    def test_create_user_with_role_and_department(self):
        r = self.client.post(reverse("accounts:user_create"), self._payload())
        user = User.objects.get(username="newbie")
        self.assertRedirects(r, reverse("accounts:user_detail", args=[user.pk]))
        self.assertTrue(user.check_password(PW))
        self.assertEqual(user.department, self.dept)
        self.assertEqual(list(user.groups.values_list("name", flat=True)), ["Support Staff"])
        self.assertEqual(user.employee_id, "E100")

    def test_create_rejects_weak_and_mismatched_passwords(self):
        r = self.client.post(reverse("accounts:user_create"), self._payload(password1="12345678", password2="12345678"))
        self.assertEqual(r.status_code, 200)
        self.assertFalse(User.objects.filter(username="newbie").exists())
        r = self.client.post(reverse("accounts:user_create"), self._payload(password2="Different-Pass-9!"))
        self.assertContains(r, "didn&#x27;t match")

    def test_create_rejects_duplicate_email_and_employee_id(self):
        make_user("other", email="dup@example.test", employee_id="E100")
        r = self.client.post(reverse("accounts:user_create"), self._payload(email="DUP@example.test"))
        self.assertContains(r, "email address already exists")
        r = self.client.post(reverse("accounts:user_create"), self._payload(email="x@example.test"))
        self.assertEqual(r.status_code, 200)
        self.assertFalse(User.objects.filter(username="newbie").exists())

    def test_create_requires_email_and_valid_phone(self):
        r = self.client.post(reverse("accounts:user_create"), self._payload(email="", phone="abc"))
        self.assertEqual(r.status_code, 200)
        self.assertFalse(User.objects.filter(username="newbie").exists())

    def test_blank_employee_id_saved_as_null(self):
        self.client.post(reverse("accounts:user_create"), self._payload(employee_id=""))
        self.assertIsNone(User.objects.get(username="newbie").employee_id)

    def test_update_user_changes_roles(self):
        t = make_user("t1", "Requester")
        r = self.client.post(reverse("accounts:user_update", args=[t.pk]), {
            "first_name": "T", "last_name": "One", "email": "t1@example.test", "employee_id": "", "designation": "X",
            "phone": "", "department": "", "is_active": "on",
            "roles": [Group.objects.get(name="Auditor").pk, Group.objects.get(name="Vendor Manager").pk]})
        self.assertRedirects(r, reverse("accounts:user_detail", args=[t.pk]))
        self.assertEqual(set(t.groups.values_list("name", flat=True)), {"Auditor", "Vendor Manager"})

    def test_cannot_deactivate_self_via_form_or_toggle(self):
        r = self.client.post(reverse("accounts:user_update", args=[self.admin.pk]), {
            "first_name": "", "last_name": "", "email": "adm@example.test", "employee_id": "", "designation": "",
            "phone": "", "department": ""})
        self.assertContains(r, "cannot deactivate your own account")
        self.client.post(reverse("accounts:user_toggle_active", args=[self.admin.pk]))
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_toggle_deactivates_and_blocks_login(self):
        t = make_user("t1")
        self.client.post(reverse("accounts:user_toggle_active", args=[t.pk]))
        t.refresh_from_db()
        self.assertFalse(t.is_active)
        other = self.client_class()
        self.assertFalse(other.login(username="t1", password=PW))
        self.client.post(reverse("accounts:user_toggle_active", args=[t.pk]))
        t.refresh_from_db()
        self.assertTrue(t.is_active)

    def test_deactivation_ends_existing_session(self):
        t = make_user("t1")
        other = self.client_class()
        other.login(username="t1", password=PW)
        self.assertEqual(other.get(reverse("dashboard:home")).status_code, 200)
        self.client.post(reverse("accounts:user_toggle_active", args=[t.pk]))
        self.assertEqual(other.get(reverse("dashboard:home")).status_code, 302)

    def test_admin_password_reset(self):
        t = make_user("t1")
        new = "Another-Str0ng-Pass!"
        r = self.client.post(reverse("accounts:user_password_reset", args=[t.pk]), {"new_password1": new, "new_password2": new})
        self.assertRedirects(r, reverse("accounts:user_detail", args=[t.pk]))
        t.refresh_from_db()
        self.assertTrue(t.check_password(new))

    def test_password_reset_requires_permission(self):
        make_user("mgr", "Ticket Manager")
        t = make_user("t1")
        self.client.login(username="mgr", password=PW)
        self.assertEqual(self.client.get(reverse("accounts:user_password_reset", args=[t.pk])).status_code, 403)

    def test_roles_field_hidden_without_assign_permission(self):
        # a user who can add users but cannot assign roles
        limited = Group.objects.create(name="Limited")
        limited.permissions.add(*Permission.objects.filter(codename__in=["add_user", "view_user"]))
        make_user("lim").groups.add(limited)
        self.client.login(username="lim", password=PW)
        self.assertNotContains(self.client.get(reverse("accounts:user_create")), 'name="roles"')
        self.client.post(reverse("accounts:user_create"),
                         self._payload(username="viaLimited", email="v@example.test", employee_id="E9"))
        self.assertEqual(User.objects.get(username="viaLimited").groups.count(), 0)

    def test_inactive_department_not_offered_for_users(self):
        Department.objects.create(name="Old", code="OLD", is_active=False)
        r = self.client.get(reverse("accounts:user_create"))
        self.assertContains(r, "Finance")
        self.assertNotContains(r, ">Old<")


class UserListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("adm", "System Administrator")
        cls.dept = Department.objects.create(name="Finance", code="FIN")
        for i in range(25):
            make_user(f"user{i:02d}", first_name=f"First{i:02d}", last_name="Tester",
                      department=cls.dept if i % 2 == 0 else None, is_active=i % 5 != 0)

    def setUp(self):
        self.client.login(username="adm", password=PW)

    def test_pagination(self):
        r = self.client.get(reverse("accounts:user_list"))
        self.assertEqual(len(r.context["users"]), 20)
        r = self.client.get(reverse("accounts:user_list"), {"page": 2})
        self.assertEqual(len(r.context["users"]), 6)  # 26 total incl. admin

    def test_search_and_filters(self):
        r = self.client.get(reverse("accounts:user_list"), {"q": "First07"})
        self.assertEqual([u.username for u in r.context["users"]], ["user07"])
        r = self.client.get(reverse("accounts:user_list"), {"department": self.dept.pk, "status": "active"})
        self.assertTrue(all(u.department == self.dept and u.is_active for u in r.context["users"]))
        r = self.client.get(reverse("accounts:user_list"), {"role": Group.objects.get(name="System Administrator").pk})
        self.assertEqual([u.username for u in r.context["users"]], ["adm"])

    def test_sorting_and_invalid_sort_falls_back(self):
        r = self.client.get(reverse("accounts:user_list"), {"sort": "-username"})
        names = [u.username for u in r.context["users"]]
        self.assertEqual(names, sorted(names, reverse=True))
        r = self.client.get(reverse("accounts:user_list"), {"sort": "password; drop"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["sort"], "username")

    def test_empty_state(self):
        r = self.client.get(reverse("accounts:user_list"), {"q": "zzzz-no-match"})
        self.assertContains(r, "No users match your filters")


class DepartmentViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        make_user("adm", "System Administrator")

    def setUp(self):
        self.client.login(username="adm", password=PW)

    def test_create_and_edit(self):
        r = self.client.post(reverse("accounts:department_create"), {"name": "IT", "code": "it", "is_active": "on"})
        self.assertRedirects(r, reverse("accounts:department_list"))
        d = Department.objects.get(name="IT")
        self.assertEqual(d.code, "IT")
        self.client.post(reverse("accounts:department_update", args=[d.pk]), {"name": "Information Technology", "code": "IT", "is_active": "on"})
        d.refresh_from_db()
        self.assertEqual(d.name, "Information Technology")

    def test_duplicate_name_and_code_rejected(self):
        Department.objects.create(name="IT", code="IT")
        r = self.client.post(reverse("accounts:department_create"), {"name": "it", "code": "IT2", "is_active": "on"})
        self.assertContains(r, "already exists")
        r = self.client.post(reverse("accounts:department_create"), {"name": "Other", "code": "IT", "is_active": "on"})
        self.assertEqual(Department.objects.filter(name="Other").count(), 0)

    def test_parent_cycle_blocked_in_form(self):
        a = Department.objects.create(name="A", code="A")
        b = Department.objects.create(name="B", code="B", parent=a)
        r = self.client.post(reverse("accounts:department_update", args=[a.pk]),
                             {"name": "A", "code": "A", "parent": b.pk, "is_active": "on"})
        self.assertEqual(r.status_code, 200)
        a.refresh_from_db()
        self.assertIsNone(a.parent)

    def test_toggle_active(self):
        d = Department.objects.create(name="A", code="A")
        self.client.post(reverse("accounts:department_toggle_active", args=[d.pk]))
        d.refresh_from_db()
        self.assertFalse(d.is_active)

    def test_user_count_and_filter(self):
        d = Department.objects.create(name="A", code="A")
        make_user("u1", department=d)
        r = self.client.get(reverse("accounts:department_list"), {"q": "A"})
        self.assertEqual(r.context["departments"][0].user_count, 1)


class RoleViewTests(TestCase):
    def test_role_list_and_detail(self):
        make_user("adm", "System Administrator")
        self.client.login(username="adm", password=PW)
        r = self.client.get(reverse("accounts:role_list"))
        for name in ROLE_NAMES:
            self.assertContains(r, name)
        role = Group.objects.get(name="System Administrator")
        r = self.client.get(reverse("accounts:role_detail", args=[role.pk]))
        self.assertContains(r, "Can add user")
        self.assertContains(r, "adm")

    def test_role_detail_hides_superusers_from_admin_role(self):
        root = User.objects.create_superuser("rootuser", "root@example.test", PW)
        role = Group.objects.get(name="System Administrator")
        root.groups.add(role)
        make_user("adm", "System Administrator")
        self.client.login(username="adm", password=PW)
        self.assertNotContains(self.client.get(reverse("accounts:role_detail", args=[role.pk])), "rootuser")


class ProfileTests(TestCase):
    def setUp(self):
        self.user = make_user("me", "Requester", first_name="Me")
        self.client.login(username="me", password=PW)

    def test_profile_update_limited_fields(self):
        r = self.client.post(reverse("accounts:profile"), {
            "first_name": "Changed", "last_name": "Name", "email": "me2@example.test", "phone": "+880 1700 111111",
            "designation": "CEO", "department": "", "is_active": ""})
        self.assertRedirects(r, reverse("accounts:profile"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Changed")
        self.assertEqual(self.user.designation, "")  # not user-editable
        self.assertTrue(self.user.is_active)

    def test_profile_email_must_be_unique(self):
        make_user("other", email="taken@example.test")
        r = self.client.post(reverse("accounts:profile"), {"first_name": "", "last_name": "", "email": "TAKEN@example.test", "phone": ""})
        self.assertContains(r, "already exists")

    def test_password_change(self):
        new = "Brand-New-Pass-42!"
        r = self.client.post(reverse("accounts:password_change"), {
            "old_password": PW, "new_password1": new, "new_password2": new})
        self.assertRedirects(r, reverse("accounts:profile"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(new))
        self.assertEqual(self.client.get(reverse("accounts:profile")).status_code, 200)  # session kept

    def test_password_change_wrong_old_password(self):
        r = self.client.post(reverse("accounts:password_change"), {
            "old_password": "nope", "new_password1": "Brand-New-Pass-42!", "new_password2": "Brand-New-Pass-42!"})
        self.assertEqual(r.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(PW))


class PageRenderTests(TestCase):
    """Every GET page renders for an administrator (catches template errors)."""

    def test_all_pages_render(self):
        make_user("adm", "System Administrator")
        t = make_user("t1")
        d = Department.objects.create(name="A", code="A")
        role = Group.objects.get(name="Auditor")
        self.client.login(username="adm", password=PW)
        urls = [
            reverse("dashboard:home"), reverse("accounts:profile"), reverse("accounts:password_change"),
            reverse("accounts:user_list"), reverse("accounts:user_create"),
            reverse("accounts:user_detail", args=[t.pk]), reverse("accounts:user_update", args=[t.pk]),
            reverse("accounts:user_password_reset", args=[t.pk]),
            reverse("accounts:department_list"), reverse("accounts:department_create"),
            reverse("accounts:department_update", args=[d.pk]),
            reverse("accounts:role_list"), reverse("accounts:role_detail", args=[role.pk]),
        ]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)
