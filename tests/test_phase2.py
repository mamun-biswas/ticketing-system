import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department
from apps.audit_logs import services
from apps.audit_logs.models import (AuditAction, AuditLog, ImmutableRecordError, LoginEvent, LoginHistory)

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role=None, **kwargs):
    kwargs.setdefault("email", f"{username}@example.test")
    user = User.objects.create_user(username, password=PW, **kwargs)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def entries(**kw):
    return AuditLog.objects.filter(**kw)


class AppendOnlyTests(TestCase):
    def setUp(self):
        self.log = AuditLog.objects.create(actor_username="x", action=AuditAction.OTHER, object_repr="r")
        self.event = LoginHistory.objects.create(username_attempted="x", event=LoginEvent.LOGIN)

    def test_cannot_modify_or_delete(self):
        self.log.object_repr = "changed"
        with self.assertRaises(ImmutableRecordError):
            self.log.save()
        with self.assertRaises(ImmutableRecordError):
            self.log.delete()
        with self.assertRaises(ImmutableRecordError):
            AuditLog.objects.all().update(object_repr="z")
        with self.assertRaises(ImmutableRecordError):
            AuditLog.objects.all().delete()
        with self.assertRaises(ImmutableRecordError):
            self.event.save()
        with self.assertRaises(ImmutableRecordError):
            LoginHistory.objects.all().delete()
        self.assertEqual(AuditLog.objects.get(pk=self.log.pk).object_repr, "r")

    def test_deleting_user_keeps_history(self):
        u = make_user("gone")
        services.log_action(actor=u, action=AuditAction.OTHER, obj=u)
        LoginHistory.objects.create(user=u, username_attempted="gone", event=LoginEvent.LOGIN)
        u.delete()
        log = AuditLog.objects.get(actor_username="gone")
        self.assertIsNone(log.actor)
        self.assertEqual(log.object_repr, "gone")
        self.assertTrue(LoginHistory.objects.filter(username_attempted="gone", user__isnull=True).exists())


class ServiceTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_log_action_records_context(self):
        u = make_user("actor")
        req = self.factory.get("/", REMOTE_ADDR="10.1.2.3", HTTP_USER_AGENT="UA" * 200)
        log = services.log_action(actor=u, action=AuditAction.CREATE, obj=u, changes={"a": [None, "b"]}, request=req)
        self.assertEqual(log.actor, u)
        self.assertEqual(log.actor_username, "actor")
        self.assertEqual(log.ip_address, "10.1.2.3")
        self.assertEqual(len(log.user_agent), 255)
        self.assertEqual(log.object_id, str(u.pk))
        self.assertEqual(log.content_type, ContentType.objects.get_for_model(User))
        self.assertEqual(log.changes, {"a": [None, "b"]})

    def test_sensitive_keys_never_stored(self):
        u = make_user("actor")
        log = services.log_action(actor=u, action=AuditAction.UPDATE, obj=u,
                                  changes={"password": ["a", "b"], "new_password1": [None, "x"], "email": ["a", "b"]})
        self.assertEqual(list(log.changes), ["email"])
        self.assertEqual(services.snapshot_diff({"password": "a", "x": 1}, {"password": "b", "x": 2}), {"x": [1, 2]})

    def test_forwarded_for_ignored_by_default_and_used_when_enabled(self):
        req = self.factory.get("/", REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="203.0.113.9, 10.0.0.1")
        self.assertEqual(services.get_client_ip(req), "10.0.0.1")
        with override_settings(AUDIT_TRUST_X_FORWARDED_FOR=True):
            self.assertEqual(services.get_client_ip(req), "203.0.113.9")
            bad = self.factory.get("/", REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="not-an-ip")
            self.assertEqual(services.get_client_ip(bad), "10.0.0.1")

    def test_system_actor_and_anonymous(self):
        log = services.log_action(actor=None, action=AuditAction.OTHER, object_repr="job")
        self.assertEqual(log.actor_username, "system")
        self.assertIsNone(log.ip_address)

    def test_log_changes_splits_roles_and_permissions(self):
        u = make_user("actor")
        out = services.log_changes(actor=u, obj=u, changes={"email": ["a", "b"], "roles": [[], ["Auditor"]],
                                                           "is_staff": [False, True]})
        self.assertEqual({e.action for e in out}, {"update", "role_change", "permission_change"})
        self.assertEqual(services.log_changes(actor=u, obj=u, changes={}), [])

    def test_change_rows_formatting(self):
        log = AuditLog.objects.create(actor_username="x", action="update",
                                      changes={"is_active": [True, False], "roles": [[], ["A", "B"]], "phone": [None, "1"]})
        rows = {r[0]: r[1:] for r in services.change_rows(log)}
        self.assertEqual(rows["Is active"], ("Yes", "No"))
        self.assertEqual(rows["Roles"], ("—", "A, B"))
        self.assertEqual(rows["Phone"], ("—", "1"))


class AuditedViewsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("adm", "System Administrator")
        cls.dept = Department.objects.create(name="Finance", code="FIN")

    def setUp(self):
        self.client.login(username="adm", password=PW)  # sign-ins go to LoginHistory, not AuditLog

    def _payload(self, **over):
        data = {"username": "newbie", "first_name": "New", "last_name": "Person", "email": "newbie@example.test",
                "employee_id": "E100", "designation": "Analyst", "phone": "", "department": self.dept.pk,
                "is_active": "on", "password1": PW, "password2": PW,
                "roles": [Group.objects.get(name="Support Staff").pk]}
        data.update(over)
        return data

    def _update_payload(self, **over):
        data = {"first_name": "T", "last_name": "One", "email": "t1@example.test", "employee_id": "",
                "designation": "", "phone": "", "department": "", "is_active": "on"}
        data.update(over)
        return data

    def test_user_create_logged_without_password(self):
        self.client.post(reverse("accounts:user_create"), self._payload(), REMOTE_ADDR="192.0.2.7")
        user = User.objects.get(username="newbie")
        log = entries(action="create", object_id=str(user.pk)).get()
        self.assertEqual(log.actor, self.admin)
        self.assertEqual(log.object_repr, "newbie")
        self.assertEqual(log.ip_address, "192.0.2.7")
        self.assertEqual(log.changes["email"], [None, "newbie@example.test"])
        self.assertEqual(log.changes["roles"], [None, ["Support Staff"]])
        self.assertEqual(log.changes["department"], [None, "Finance"])
        self.assertNotIn("password", json.dumps(log.changes).lower())
        self.assertNotIn(PW, json.dumps(log.changes))

    def test_user_update_logs_only_changes(self):
        t = make_user("t1", designation="Old")
        self.client.post(reverse("accounts:user_update", args=[t.pk]),
                         self._update_payload(designation="New", department=self.dept.pk))
        log = entries(action="update", object_id=str(t.pk)).get()
        self.assertEqual(log.changes["designation"], ["Old", "New"])
        self.assertEqual(log.changes["department"], [None, "Finance"])
        self.assertNotIn("email", log.changes)

    def test_no_entry_when_nothing_changed(self):
        t = make_user("t1", first_name="T", last_name="One")
        self.client.post(reverse("accounts:user_update", args=[t.pk]), self._update_payload())
        self.assertEqual(entries(object_id=str(t.pk)).count(), 0)

    def test_role_change_is_its_own_entry(self):
        t = make_user("t1", "Requester", first_name="T", last_name="One")
        self.client.post(reverse("accounts:user_update", args=[t.pk]),
                         self._update_payload(roles=[Group.objects.get(name="Auditor").pk]))
        log = entries(action="role_change", object_id=str(t.pk)).get()
        self.assertEqual(log.changes["roles"], [["Requester"], ["Auditor"]])
        self.assertEqual(entries(action="update", object_id=str(t.pk)).count(), 0)

    def test_toggle_logs_activate_and_deactivate(self):
        t = make_user("t1")
        self.client.post(reverse("accounts:user_toggle_active", args=[t.pk]))
        self.client.post(reverse("accounts:user_toggle_active", args=[t.pk]))
        acts = list(entries(object_id=str(t.pk)).order_by("id").values_list("action", flat=True))
        self.assertEqual(acts, ["deactivate", "activate"])

    def test_blocked_self_deactivation_not_logged(self):
        self.client.post(reverse("accounts:user_toggle_active", args=[self.admin.pk]))
        self.assertEqual(entries(action="deactivate").count(), 0)

    def test_password_reset_logged_without_secret(self):
        t = make_user("t1")
        new = "Another-Str0ng-Pass!"
        self.client.post(reverse("accounts:user_password_reset", args=[t.pk]), {"new_password1": new, "new_password2": new})
        log = entries(action="password_reset", object_id=str(t.pk)).get()
        self.assertEqual(log.changes, {})
        self.assertNotIn(new, json.dumps(log.changes) + log.object_repr)

    def test_own_password_change_and_profile_update_logged(self):
        new = "Brand-New-Pass-42!"
        self.client.post(reverse("accounts:password_change"), {"old_password": PW, "new_password1": new, "new_password2": new})
        self.assertEqual(entries(action="password_change", object_id=str(self.admin.pk)).count(), 1)
        self.client.post(reverse("accounts:profile"), {"first_name": "Chg", "last_name": "", "email": "adm@example.test", "phone": ""})
        log = entries(action="update", object_id=str(self.admin.pk)).get()
        self.assertEqual(log.changes["first_name"], [None, "Chg"])  # blank is recorded as null

    def test_department_actions_logged(self):
        self.client.post(reverse("accounts:department_create"), {"name": "IT", "code": "it", "is_active": "on"})
        d = Department.objects.get(name="IT")
        self.assertEqual(entries(action="create", object_id=str(d.pk), object_repr="IT").count(), 1)
        self.client.post(reverse("accounts:department_update", args=[d.pk]), {"name": "IT Dept", "code": "IT", "is_active": "on"})
        log = entries(action="update", object_id=str(d.pk)).get()
        self.assertEqual(log.changes["name"], ["IT", "IT Dept"])
        self.client.post(reverse("accounts:department_toggle_active", args=[d.pk]))
        self.assertEqual(entries(action="deactivate", object_id=str(d.pk)).count(), 1)

    def test_failed_validation_logs_nothing(self):
        self.client.post(reverse("accounts:user_create"), self._payload(password1="123", password2="123"))
        self.assertEqual(entries(action="create").count(), 0)

    def test_audit_failure_rolls_back_the_change(self):
        """Fail closed: if the audit entry cannot be written, the change is not saved."""
        self.client.raise_request_exception = False
        with mock.patch("apps.accounts.views.log_changes", side_effect=RuntimeError("boom")):
            r = self.client.post(reverse("accounts:user_create"), self._payload())
        self.assertEqual(r.status_code, 500)
        self.assertFalse(User.objects.filter(username="newbie").exists())


class AdminSiteAuditTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = User.objects.create_superuser("root", "root@example.test", PW)
        cls.target = make_user("t1", first_name="T", last_name="One")

    def setUp(self):
        self.client.login(username="root", password=PW)

    def test_group_permission_change_is_audited(self):
        # uses its own role so the test does not depend on the default roles' permissions
        group = Group.objects.create(name="Temp Role")
        group.permissions.add(Permission.objects.get(codename="view_department"))
        perm = Permission.objects.get(codename="view_user")
        self.client.post(reverse("admin:auth_group_change", args=[group.pk]),
                         {"name": "Temp Role", "permissions": [perm.pk]})
        log = entries(action="permission_change", object_id=str(group.pk)).get()
        self.assertEqual(log.source, "admin")
        self.assertEqual(log.actor, self.root)
        self.assertEqual(log.changes["permissions"][0], ["Accounts | department | Can view department"])
        self.assertEqual(log.changes["permissions"][1], ["Accounts | user | Can view user"])

    def test_user_admin_group_change_and_password_change(self):
        group = Group.objects.get(name="Auditor")
        data = {"username": "t1", "email": "t1@example.test", "first_name": "T", "last_name": "One",
                "is_active": "on", "groups": [group.pk], "employee_id": "", "designation": "", "phone": "",
                "department": "", "last_login_0": "", "last_login_1": "", "date_joined_0": "2026-01-01",
                "date_joined_1": "00:00:00"}
        r = self.client.post(reverse("admin:accounts_user_change", args=[self.target.pk]), data)
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["adminform"].form.errors)
        log = entries(action="role_change", object_id=str(self.target.pk)).get()
        self.assertEqual(log.changes["groups"], [[], ["Auditor"]])
        new = "Admin-Set-Pass-77!"
        r = self.client.post(f"/admin/accounts/user/{self.target.pk}/password/", {"password1": new, "password2": new})
        self.assertEqual(r.status_code, 302)
        log = entries(action="password_reset", object_id=str(self.target.pk)).get()
        self.assertEqual(log.source, "admin")
        self.assertNotIn(new, json.dumps(log.changes))

    def test_admin_create_and_delete_audited(self):
        r = self.client.post(reverse("admin:accounts_department_add"), {"name": "Ops", "code": "OPS", "is_active": "on"})
        self.assertEqual(r.status_code, 302)
        d = Department.objects.get(name="Ops")
        self.assertEqual(entries(action="create", object_id=str(d.pk), source="admin").count(), 1)
        pk = d.pk
        self.client.post(reverse("admin:accounts_department_delete", args=[pk]), {"post": "yes"})
        self.assertEqual(entries(action="delete", object_id=str(pk), source="admin").count(), 1)

    def test_audit_models_read_only_in_admin(self):
        AuditLog.objects.create(actor_username="x", action="other")
        self.assertEqual(self.client.get(reverse("admin:audit_logs_auditlog_changelist")).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:audit_logs_auditlog_add")).status_code, 403)


class LoginHistoryTests(TestCase):
    def test_success_logout_and_failure(self):
        u = make_user("alice")
        self.client.post(reverse("accounts:login"), {"username": "alice", "password": PW}, REMOTE_ADDR="198.51.100.4",
                         HTTP_USER_AGENT="TestBrowser/1.0")
        e = LoginHistory.objects.get(event="login")
        self.assertEqual((e.user, e.username_attempted, e.ip_address, e.user_agent), (u, "alice", "198.51.100.4", "TestBrowser/1.0"))
        self.client.post(reverse("accounts:logout"))
        self.assertEqual(LoginHistory.objects.filter(event="logout", user=u).count(), 1)
        self.client.post(reverse("accounts:login"), {"username": "alice", "password": "wrong-password-secret"})
        f = LoginHistory.objects.get(event="login_failed")
        self.assertEqual((f.user, f.username_attempted), (u, "alice"))
        for row in LoginHistory.objects.all():
            self.assertNotIn("wrong-password-secret", f"{row.username_attempted}{row.user_agent}")

    def test_unknown_user_and_inactive_user_failures(self):
        make_user("sleepy", is_active=False)
        self.client.post(reverse("accounts:login"), {"username": "nobody", "password": "x"})
        self.client.post(reverse("accounts:login"), {"username": "sleepy", "password": PW})
        self.assertEqual(LoginHistory.objects.filter(event="login_failed").count(), 2)
        self.assertTrue(LoginHistory.objects.filter(username_attempted="nobody", user__isnull=True).exists())
        self.assertFalse(LoginHistory.objects.filter(event="login").exists())


class ViewerAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("adm", "System Administrator")
        cls.auditor = make_user("aud", "Auditor")
        cls.requester = make_user("req", "Requester")
        cls.log = AuditLog.objects.create(actor_username="adm", action="update", object_repr="thing",
                                          changes={"email": ["a", "b"]})

    def test_anonymous_redirected(self):
        for name in ["audit_logs:log_list", "audit_logs:login_list"]:
            r = self.client.get(reverse(name))
            self.assertEqual(r.status_code, 302)
        self.assertEqual(self.client.get(reverse("audit_logs:log_detail", args=[self.log.pk])).status_code, 302)

    def test_requester_and_manager_forbidden(self):
        make_user("mgr", "Ticket Manager")
        for who in ["req", "mgr"]:
            self.client.login(username=who, password=PW)
            for url in [reverse("audit_logs:log_list"), reverse("audit_logs:login_list"),
                        reverse("audit_logs:log_detail", args=[self.log.pk])]:
                self.assertEqual(self.client.get(url).status_code, 403, (who, url))

    def test_admin_and_auditor_allowed(self):
        for who in ["adm", "aud"]:
            self.client.login(username=who, password=PW)
            for url in [reverse("audit_logs:log_list"), reverse("audit_logs:login_list"),
                        reverse("audit_logs:log_detail", args=[self.log.pk])]:
                self.assertEqual(self.client.get(url).status_code, 200, (who, url))

    def test_sidebar_entries_follow_permissions(self):
        self.client.login(username="req", password=PW)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertNotIn(reverse("audit_logs:log_list"), html)
        self.client.login(username="aud", password=PW)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn(reverse("audit_logs:log_list"), html)
        self.assertIn(reverse("audit_logs:login_list"), html)

    def test_no_write_methods_exposed(self):
        self.client.login(username="adm", password=PW)
        for url in [reverse("audit_logs:log_list"), reverse("audit_logs:log_detail", args=[self.log.pk])]:
            self.assertEqual(self.client.post(url).status_code, 405)
        self.assertEqual(self.client.delete(reverse("audit_logs:log_detail", args=[self.log.pk])).status_code, 405)

    def test_roles_migration_grants(self):
        def codes(role):
            return set(Group.objects.get(name=role).permissions.filter(content_type__app_label="audit_logs").values_list("codename", flat=True))
        self.assertEqual(codes("System Administrator"), {"view_auditlog", "view_loginhistory"})
        self.assertEqual(codes("Auditor"), {"view_auditlog", "view_loginhistory"})
        for role in ["Ticket Manager", "Support Staff", "Vendor Manager", "Requester"]:
            self.assertEqual(codes(role), set())
        self.assertFalse(Permission.objects.filter(content_type__app_label="audit_logs", codename__startswith="delete").exists())


class ViewerFeatureTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("adm", "System Administrator")
        cls.user_ct = ContentType.objects.get_for_model(User)
        for i in range(30):
            AuditLog.objects.create(actor_username="alice" if i % 2 else "bob", action="update" if i % 3 else "create",
                                    content_type=cls.user_ct, object_id=str(i), object_repr=f"rec{i:02d}")
        AuditLog.objects.create(actor_username="old", action="delete", object_repr="ancient")
        for i in range(30):
            LoginHistory.objects.create(username_attempted=f"u{i}", event="login" if i % 2 else "login_failed")

    def setUp(self):
        self.client.login(username="adm", password=PW)

    def test_pagination_and_ordering(self):
        r = self.client.get(reverse("audit_logs:log_list"))
        self.assertEqual(len(r.context["logs"]), 25)
        ids = [l.pk for l in r.context["logs"]]
        self.assertEqual(ids, sorted(ids, reverse=True))
        r = self.client.get(reverse("audit_logs:log_list"), {"page": 2})
        self.assertGreaterEqual(len(r.context["logs"]), 5)

    def test_filters(self):
        url = reverse("audit_logs:log_list")
        r = self.client.get(url, {"actor": "ali"})
        self.assertTrue(all(l.actor_username == "alice" for l in r.context["logs"]))
        r = self.client.get(url, {"q": "rec07"})
        self.assertEqual([l.object_repr for l in r.context["logs"]], ["rec07"])
        r = self.client.get(url, {"action": "delete"})
        self.assertEqual([l.object_repr for l in r.context["logs"]], ["ancient"])
        r = self.client.get(url, {"model": self.user_ct.pk, "object_id": "5"})
        self.assertEqual([l.object_repr for l in r.context["logs"]], ["rec05"])
        r = self.client.get(url, {"action": "bogus"})
        self.assertEqual(r.status_code, 200)

    def test_date_filters(self):
        url = reverse("audit_logs:log_list")
        today = timezone.localdate()
        tomorrow = today + timedelta(days=1)
        self.assertGreater(len(self.client.get(url, {"date_from": today}).context["logs"]), 0)
        self.assertEqual(len(self.client.get(url, {"date_from": tomorrow}).context["logs"]), 0)
        self.assertEqual(len(self.client.get(url, {"date_to": today - timedelta(days=1)}).context["logs"]), 0)

    def test_empty_state(self):
        r = self.client.get(reverse("audit_logs:log_list"), {"q": "zzz-nothing"})
        self.assertContains(r, "No audit entries match your filters")

    def test_detail_shows_changes(self):
        log = AuditLog.objects.create(actor_username="adm", action="update", object_repr="thing",
                                      changes={"is_active": [True, False]})
        r = self.client.get(reverse("audit_logs:log_detail", args=[log.pk]))
        self.assertContains(r, "Is active")
        self.assertContains(r, "Yes")
        self.assertEqual(self.client.get(reverse("audit_logs:log_detail", args=[999999])).status_code, 404)

    def test_login_history_filters_and_pagination(self):
        url = reverse("audit_logs:login_list")
        r = self.client.get(url)
        self.assertEqual(len(r.context["events"]), 25)
        r = self.client.get(url, {"event": "login_failed"})
        self.assertTrue(all(e.event == "login_failed" for e in r.context["events"]))
        r = self.client.get(url, {"q": "u17"})
        self.assertEqual([e.username_attempted for e in r.context["events"]], ["u17"])

    def test_user_detail_shows_recent_activity_with_permission(self):
        t = make_user("t1")
        services.log_action(actor=self.admin, action="update", obj=t, changes={"email": ["a", "b"]})
        r = self.client.get(reverse("accounts:user_detail", args=[t.pk]))
        self.assertContains(r, "Recent activity")
        self.assertContains(r, "View full history")
        make_user("mgr", "Ticket Manager")
        self.client.login(username="mgr", password=PW)
        self.assertNotContains(self.client.get(reverse("accounts:user_detail", args=[t.pk])), "Recent activity")


class SettingsTests(TestCase):
    def test_saving_requests_are_atomic(self):
        """Since ARCH-001 (Dec 2026) saving requests get their transaction from WriteRequestTransactionMiddleware
        (last in MIDDLEWARE) instead of ATOMIC_REQUESTS; behaviour is tested in tests/test_request_transactions.py."""
        from django.conf import settings
        self.assertEqual(settings.MIDDLEWARE[-1], "apps.common.middleware.WriteRequestTransactionMiddleware")
        self.assertFalse(settings.DATABASES["default"]["ATOMIC_REQUESTS"])
