"""Production-readiness review, step 4 (quality and polish): L4, L5, L6, L8."""
import io
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import AuditLog, LoginHistory
from apps.audit_logs.services import log_action
from apps.common.views import SortMixin
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


class DepartmentVisibilityTests(TestCase):
    """L4: Requester no longer holds accounts.view_department; staff roles keep it."""

    def test_role_permissions(self):
        perm = Permission.objects.get(content_type__app_label="accounts", codename="view_department")
        self.assertFalse(Group.objects.get(name="Requester").permissions.filter(pk=perm.pk).exists())
        for role in ("System Administrator", "Ticket Manager", "Support Staff", "Vendor Manager", "Auditor"):
            self.assertTrue(Group.objects.get(name=role).permissions.filter(pk=perm.pk).exists(), role)

    def test_requester_has_no_department_page_or_menu(self):
        make_user("req", "Requester")
        self.client.login(username="req", password=PW)
        self.assertEqual(self.client.get(reverse("accounts:department_list")).status_code, 403)
        self.assertNotContains(self.client.get(reverse("dashboard:home")), reverse("accounts:department_list"))

    def test_migration_is_reversible(self):
        from importlib import import_module

        from django.apps import apps as global_apps

        mig = import_module("apps.accounts.migrations.0005_requester_no_departments")
        mig.restore(global_apps, None)
        perm = Permission.objects.get(content_type__app_label="accounts", codename="view_department")
        self.assertTrue(Group.objects.get(name="Requester").permissions.filter(pk=perm.pk).exists())
        mig.remove(global_apps, None)
        self.assertFalse(Group.objects.get(name="Requester").permissions.filter(pk=perm.pk).exists())


class _SortView(SortMixin):
    sorts = {"name": ("name",), "status": ("status", "-created_at")}
    default_sort = "-name"

    def __init__(self, query):
        self.request = RequestFactory().get("/x/", query)


class SortMixinTests(TestCase):
    """L5: one shared, whitelisted sort implementation for list pages."""

    def setUp(self):
        Vendor.objects.create(name="Beta", status="active")
        Vendor.objects.create(name="Alpha", status="inactive")
        Vendor.objects.create(name="Gamma", status="active")

    def names(self, query):
        view = _SortView(query)
        return view, [v.name for v in view.apply_sort(Vendor.objects.all())]

    def test_default_and_directions(self):
        view, names = self.names({})
        self.assertEqual((view.sort, names), ("-name", ["Gamma", "Beta", "Alpha"]))
        self.assertEqual(self.names({"sort": "name"})[1], ["Alpha", "Beta", "Gamma"])

    def test_unknown_or_malformed_sort_falls_back(self):
        for bad in ("password", "--name", "name;drop", ""):
            view, _ = self.names({"sort": bad})
            self.assertEqual(view.sort, "-name", bad)

    def test_descending_mirrors_secondary_fields(self):
        view = _SortView({"sort": "-status"})
        qs = view.apply_sort(Vendor.objects.all())
        self.assertEqual(list(qs.query.order_by), ["-status", "created_at"])

    def test_sort_urls_keep_filters_drop_page_and_toggle(self):
        view = _SortView({"sort": "name", "q": "a", "page": "3"})
        view.apply_sort(Vendor.objects.all())
        urls = view.sort_urls()
        self.assertEqual(urls["name"], "?sort=-name&q=a")
        self.assertEqual(urls["status"], "?sort=status&q=a")

    def test_list_pages_still_sort(self):
        admin = User.objects.create_superuser("root", "root@example.test", PW)
        self.client.force_login(admin)
        for name, query in (("vendors:vendor_list", "?sort=-name"), ("vendors:contract_list", "?sort=vendor"),
                            ("tickets:ticket_list", "?sort=priority"), ("incidents:incident_list", "?sort=-severity"),
                            ("accounts:user_list", "?sort=-last_login")):
            r = self.client.get(reverse(name) + query)
            self.assertEqual(r.status_code, 200, name)
            self.assertEqual(r.context["sort"], query.split("=")[1], name)
        r = self.client.get(reverse("vendors:vendor_list") + "?sort=-name")
        self.assertEqual([v.name for v in r.context["vendors"]], ["Gamma", "Beta", "Alpha"])


class HtmxRemovedTests(TestCase):
    """L6: the unused HTMX bundle is gone and nothing refers to it."""

    def test_no_htmx_file_or_reference(self):
        base = Path(settings.BASE_DIR)
        self.assertFalse((base / "static" / "vendor" / "htmx").exists())
        for folder in ("templates", "static/js"):
            for path in (base / folder).rglob("*"):
                if path.is_file() and path.suffix in {".html", ".js"}:
                    self.assertNotIn("htmx", path.read_text(encoding="utf-8").lower(), path)


class AuditArchiveTests(TestCase):
    """L8: read-only export of old audit and login history for long-term archiving."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.admin = make_user("archadmin")
        old = timezone.now() - timedelta(days=800)
        with mock.patch("django.utils.timezone.now", return_value=old):
            log_action(actor=self.admin, action="update", obj=self.admin, changes={"phone": ["1", "2"]})
            LoginHistory.objects.create(user=self.admin, username_attempted="archadmin", event="login")
        log_action(actor=self.admin, action="update", obj=self.admin, changes={"phone": ["2", "3"]})

    def run_cmd(self, *args):
        out = io.StringIO()
        call_command("archive_audit", *args, "--out", self.tmp.name, stdout=out)
        return out.getvalue()

    def test_exports_only_old_entries_and_deletes_nothing(self):
        before = (AuditLog.objects.count(), LoginHistory.objects.count())
        self.run_cmd("--older-than-days", "365")
        files = sorted(p.name for p in Path(self.tmp.name).rglob("*") if p.is_file())
        self.assertEqual(len([f for f in files if f.startswith("audit-log")]), 1)
        self.assertEqual(len([f for f in files if f.startswith("login-history")]), 1)
        audit_file = next(Path(self.tmp.name).rglob("audit-log*.jsonl"))
        rows = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["changes"], {"phone": ["1", "2"]})
        self.assertEqual(rows[0]["actor_username"], "archadmin")
        manifest = json.loads(next(Path(self.tmp.name).rglob("manifest.json")).read_text(encoding="utf-8"))
        self.assertEqual(manifest["audit_log"]["rows"], 1)
        self.assertEqual(len(manifest["audit_log"]["sha256"]), 64)
        # Nothing deleted; the export itself is recorded as one new "Exported" entry.
        self.assertEqual((AuditLog.objects.count(), LoginHistory.objects.count()), (before[0] + 1, before[1]))
        self.assertEqual(AuditLog.objects.latest("id").action, "export")

    def test_refuses_too_recent_cutoff(self):
        with self.assertRaises(CommandError):
            self.run_cmd("--older-than-days", "10")

    def test_nothing_to_export(self):
        out = self.run_cmd("--older-than-days", "3650")
        self.assertIn("0 audit entries", out)


def _contrast(fg, bg):
    def lum(h):
        c = [int(h.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    a, b = lum(fg), lum(bg)
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


class AccessibilityFixTests(TestCase):
    """Automated accessibility pass (axe-core, WCAG 2.2 AA): the fixed colours and markup stay fixed."""

    def setUp(self):
        self.css = (Path(settings.BASE_DIR) / "static" / "css" / "app.css").read_text(encoding="utf-8")

    def token(self, name, dark=False):
        import re

        block = self.css.split('[data-bs-theme="dark"] {', 1)[1 if dark else 0]
        return re.search(rf"--{name}:\s*(#[0-9a-fA-F]{{6}})", block).group(1)

    def test_colour_pairs_meet_aa(self):
        self.assertGreaterEqual(_contrast(self.token("tv-sidebar-muted"), self.token("tv-sidebar-bg")), 4.5)
        self.assertGreaterEqual(_contrast(self.token("tv-sidebar-muted"), self.token("tv-sidebar-bg", dark=True)), 4.5)
        for bg in ("#ffffff", "#f1f5f9", "#f6f8ff", "#fff3f3"):
            self.assertGreaterEqual(_contrast(self.token("tv-text-2"), bg), 4.5, bg)
        self.assertGreaterEqual(_contrast("#ffffff", self.token("tv-primary", dark=True)), 4.5)
        self.assertGreaterEqual(_contrast("#ffffff", self.token("tv-danger-solid")), 4.5)

    def test_activity_filters_are_buttons(self):
        for name in ("tickets/ticket_detail.html", "incidents/incident_detail.html"):
            text = (Path(settings.BASE_DIR) / "templates" / name).read_text(encoding="utf-8")
            self.assertNotIn('<a href="#activity"', text, name)
            self.assertEqual(text.count('<button type="button"') >= 3 and text.count("data-filter="), 3, name)

    def test_live_dot_is_an_image_and_scroll_regions_script(self):
        text = (Path(settings.BASE_DIR) / "templates" / "incidents" / "incident_list.html").read_text(encoding="utf-8")
        self.assertIn('class="tv-live-dot" role="img"', text)
        js = (Path(settings.BASE_DIR) / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertIn("data-tv-scroll-region", js)
