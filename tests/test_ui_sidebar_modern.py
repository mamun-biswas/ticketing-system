"""Sidebar v2 - more modern, professional look (Dec 2026).

Gradient surface with hairline edges, a "Search or jump to" entry that opens the command palette, pill items with an
inner accent bar, quieter group labels. Fixed on the way: the icon-only (collapsed) sidebar had links and buttons
without an accessible name, and the phone menu put role="dialog" on an <aside>. The previous look is the release
"Titas_Gas_Ticketing_System_Sidebar_Scroll_Position".
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

User = get_user_model()
CSS = (Path(settings.BASE_DIR) / "static" / "css" / "app.css").read_text(encoding="utf-8")
JS = (Path(settings.BASE_DIR) / "static" / "js" / "app.js").read_text(encoding="utf-8")


class SidebarMarkupTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ada", email="ada@example.test", password="Str0ng-Test-Pass!")
        self.user.groups.add(Group.objects.get(name="Requester"))
        self.client.force_login(self.user)
        self.html = self.client.get(reverse("dashboard:home")).content.decode()
        start = self.html.index('id="tvSidebar"')
        self.sidebar = self.html[start:self.html.index('<div class="tv-main">')]

    def test_jump_entry_opens_palette(self):
        m = re.search(r'<button type="button" class="tv-nav-jump" data-palette-open[^>]*>(.*?)</button>', self.sidebar, re.S)
        self.assertIsNotNone(m)
        self.assertIn('<span class="tv-nav-text">Search or jump to…</span>', m.group(1))  # visible text = accessible name
        self.assertIn('<kbd aria-hidden="true" data-kbd-mod>Ctrl K</kbd>', m.group(1))
        self.assertNotIn("aria-label", m.group(0))
        self.assertLess(self.sidebar.index("tv-nav-jump"), self.sidebar.index('<div class="tv-sidebar-body">'))

    def test_container_is_div_without_static_label(self):
        tag = re.search(r'<(\w+) class="tv-sidebar offcanvas-lg[^>]*>', self.html)
        self.assertEqual(tag.group(1), "div")
        self.assertNotIn("aria-label", tag.group(0))
        self.assertNotIn('<aside class="tv-sidebar', self.html)
        self.assertIn('<nav class="tv-sidebar-inner" aria-label="Main">', self.sidebar)  # one landmark around everything
        self.assertLess(self.sidebar.index('class="tv-sidebar-inner"'), self.sidebar.index('class="tv-brand"'))

    def test_not_on_sign_in_page(self):
        self.client.logout()
        self.assertNotContains(self.client.get(reverse("accounts:login")), "tv-nav-jump")


class SidebarStyleTests(SimpleTestCase):
    def collapsed_rules(self):
        return "\n".join(line for line in CSS.splitlines() if "html.tv-sidebar-collapsed" in line or "clip: rect" in line)

    def test_collapsed_links_keep_their_names(self):
        rules = self.collapsed_rules()
        self.assertIn("html.tv-sidebar-collapsed .tv-nav-text { position: absolute !important;", rules)
        self.assertNotRegex(rules, r"html\.tv-sidebar-collapsed \.tv-nav-text[^{]*\{ display: none")
        self.assertIn("html.tv-sidebar-collapsed .tv-nav-group-toggle { display: none; }", rules)

    def test_v3_tokens_and_touch_size(self):
        # sidebar v3 (owner decision 3, Dec 2026) replaced the v2 gradient, glow and active ring with one solid surface;
        # see tests/test_ui_sidebar_v3.py
        for token in ("--tv-sidebar-bg", "--tv-sidebar-strong", "--tv-sidebar-indicator", "--tv-sidebar-field"):
            self.assertIn(token + ":", CSS)
        touch = CSS[CSS.rindex("@media (pointer: coarse) {"):]
        self.assertIn(".tv-nav-jump { height: 40px; }", touch)

    def test_phone_dialog_named_and_mac_key(self):
        self.assertIn('side.addEventListener("show.bs.offcanvas", function () { side.setAttribute("aria-label", "Main navigation"); });', JS)
        self.assertIn("[data-kbd-mod]", JS)
        self.assertIn("bootstrap.Offcanvas.getOrCreateInstance(side).hide()", JS)  # palette closes the phone menu first
