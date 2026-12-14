"""Dashboard: the "Development roadmap" card is removed (owner decision, Dec 2026).

Since Phase 10 the dashboard showed System Administrators a fixed list of the build phases 0-10, all "Done". It
was project-internal information with no use for running the system, duplicated docs/DEVELOPMENT_PHASES.md and had
to be edited by hand. Removed: the `ROADMAP` list and context variable (apps/dashboard/views.py), the card
(templates/dashboard/home.html) and its CSS (`.tv-roadmap`, `.tv-col-phase`, `.tv-col-status`). Everything else on
the dashboard is unchanged.
"""
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.dashboard import views
from apps.vendors.models import Vendor

User = get_user_model()
ROOT = Path(settings.BASE_DIR)


class RoadmapRemovedTests(TestCase):
    def user(self, username, role, **kw):
        user = User.objects.create_user(username, email=f"{username}@example.test", password="Str0ng-Test-Pass!", **kw)
        user.groups.add(Group.objects.get(name=role))
        return user

    def test_no_roadmap_for_any_role(self):
        vendor = Vendor.objects.create(name="Acme Software", status="active")
        users = [self.user("adm", "System Administrator"), self.user("tm", "Ticket Manager"),
                 self.user("sup", "Support Staff"), self.user("vm", "Vendor Manager"), self.user("req", "Requester"),
                 self.user("aud", "Auditor"), self.user("va", "Vendor User", vendor=vendor),
                 User.objects.create_superuser("root", email="root@example.test", password="Str0ng-Test-Pass!")]
        for user in users:
            self.client.force_login(user)
            r = self.client.get(reverse("dashboard:home"))
            self.assertEqual(r.status_code, 200, user.username)
            self.assertNotContains(r, "Development roadmap")
            self.assertNotContains(r, "tv-roadmap")
            self.assertNotIn("roadmap", r.context)

    def test_dashboard_content_still_there_for_administrators(self):
        self.client.force_login(self.user("adm", "System Administrator"))
        r = self.client.get(reverse("dashboard:home"))
        for text in ("Total tickets", "Key figures", "Created and resolved", "Recent activity"):
            self.assertContains(r, text)
        self.assertContains(r, reverse("operations:status"))  # System status stays in the sidebar

    def test_code_and_styles_removed(self):
        self.assertFalse(hasattr(views, "ROADMAP"))
        css = (ROOT / "static/css/app.css").read_text(encoding="utf-8")
        for selector in (".tv-roadmap", ".tv-col-phase", ".tv-col-status"):
            self.assertNotIn(selector, css)
        for template in (ROOT / "templates").rglob("*.html"):
            text = template.read_text(encoding="utf-8")
            self.assertNotIn("roadmap", text.lower(), str(template))
