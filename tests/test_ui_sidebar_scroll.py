"""Sidebar keeps its scroll position when a menu entry is clicked (Dec 2026).

Cause: every menu click loads a new page with a new sidebar, whose scroll area started at the top. Fix:
static/js/sidebar-init.js runs right after the sidebar markup (before the page content is drawn), applies the folded
groups, restores the position saved by the previous page in this tab (sessionStorage) and keeps the current entry in
view. The behaviour itself was checked in a real browser (see docs/phases/POST_PHASE_10_CHANGES.md section 21).
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

User = get_user_model()
JS = (Path(settings.BASE_DIR) / "static" / "js" / "sidebar-init.js").read_text(encoding="utf-8")
APP_JS = (Path(settings.BASE_DIR) / "static" / "js" / "app.js").read_text(encoding="utf-8")


class PageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ada", email="ada@example.test", password="Str0ng-Test-Pass!")
        self.user.groups.add(Group.objects.get(name="System Administrator"))
        self.client.force_login(self.user)

    def test_script_runs_right_after_sidebar(self):
        for name in ("dashboard:home", "audit_logs:log_list", "tickets:ticket_list"):
            html = self.client.get(reverse(name)).content.decode()
            m = re.search(r'<script src="/static/js/sidebar-init\.js\?v=[0-9a-f]+"></script>', html)
            self.assertIsNotNone(m, name)  # fingerprinted, so browsers never keep an old copy
            self.assertLess(html.index('<div class="tv-sidebar-body">'), m.start(), name)
            self.assertLess(m.start(), html.index('<main class="tv-content"'), name)
            self.assertNotIn(" defer", m.group(0))

    def test_not_on_sign_in_page(self):
        self.client.logout()
        html = self.client.get(reverse("accounts:login")).content.decode()
        self.assertNotIn("sidebar-init.js", html)


class ScriptTests(SimpleTestCase):
    def test_saves_and_restores_per_tab(self):
        self.assertIn('"tv-sidebar-scroll"', JS)
        self.assertIn("sessionStorage.getItem(KEY)", JS)
        self.assertIn("sessionStorage.setItem(KEY", JS)
        self.assertIn('window.addEventListener("pagehide", save)', JS)
        self.assertIn("body.scrollTop = Number(saved)", JS)

    def test_current_entry_kept_in_view(self):
        self.assertIn('querySelector(".tv-nav-link.active")', JS)

    def test_folded_groups_use_same_storage_as_app_js(self):
        self.assertIn('"tv-nav-groups"', JS)
        self.assertIn('store("tv-nav-groups"', APP_JS)
        self.assertIn('data-has-active', JS)  # the group of the current page always stays open
