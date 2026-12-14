"""Sidebar v3 (Dec 2026, owner decision 3: "more polished, modern and professional").

One solid dark surface in both themes (the v2 gradient, top glow and ringed active pill are gone), 34 px items with 16 px
icons, the current page marked by a light fill, bright text, an accent icon and a bar on the sidebar's edge (kept in the
collapsed icon rail), sentence-case group labels whose chevron shows on hover/focus or while folded (always on touch),
and scroll shading under the search field. Markup, navigation, permissions, collapse and the phone menu are unchanged.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

CSS = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")


def rule(selector):
    start = CSS.index("\n" + selector + " {") + 1
    return CSS[start:CSS.index("}", start)]


def luminance(hex_colour):
    channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    channels = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def ratio(a, b):
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def token(name, block):
    return re.search(re.escape(name) + r":\s*(#[0-9a-fA-F]{6})", block).group(1)


class SurfaceTests(SimpleTestCase):
    def test_solid_surface(self):
        sidebar = rule(".tv-sidebar")
        self.assertIn("background: var(--tv-sidebar-bg);", sidebar)
        self.assertNotIn("gradient", sidebar)
        for gone in ("--tv-sidebar-bg-2", "--tv-sidebar-glow", "--tv-sidebar-active-ring"):
            self.assertNotIn(gone, CSS)

    def test_contrast_in_both_themes(self):
        light = CSS[CSS.index(":root, [data-bs-theme=\"light\"] {"):CSS.index("[data-bs-theme=\"dark\"] {")]
        dark = CSS[CSS.index("[data-bs-theme=\"dark\"] {"):]
        dark = dark[:dark.index("}")]
        for bg in (token("--tv-sidebar-bg", light), token("--tv-sidebar-bg", dark)):
            self.assertGreaterEqual(ratio(token("--tv-sidebar-text", light), bg), 4.5)
            self.assertGreaterEqual(ratio(token("--tv-sidebar-muted", light), bg), 4.5)   # group labels are text
            self.assertGreaterEqual(ratio(token("--tv-sidebar-strong", light), bg), 4.5)
            self.assertGreaterEqual(ratio(token("--tv-sidebar-indicator", light), bg), 3)  # WCAG 1.4.11 marker

    def test_no_raw_white_left_in_the_sidebar(self):
        for selector in (".tv-brand", ".tv-brand:hover", ".tv-nav-link:hover", ".tv-nav-link.active", ".tv-collapse-btn:hover", ".tv-brand-title"):
            self.assertNotIn("#fff", rule(selector), selector)


class ItemTests(SimpleTestCase):
    def test_item_spec(self):
        link = rule(".tv-nav-link")
        self.assertIn("height: 34px;", link)
        self.assertIn("gap: 10px;", link)
        self.assertIn("font-size: var(--tv-icon-md);", rule('.tv-nav-link > [class^="icon-"]'))
        touch = CSS[CSS.rindex("@media (pointer: coarse) {"):]
        self.assertIn(".tv-nav-jump { height: 40px; }", touch)

    def test_current_page(self):
        active = rule(".tv-nav-link.active")
        self.assertIn("background: var(--tv-sidebar-active);", active)
        self.assertNotIn("box-shadow", active)  # no ring
        bar = rule(".tv-nav-link.active::before")
        self.assertIn("left: calc(-1 * var(--sp-3));", bar)  # on the sidebar's edge
        self.assertIn("background: var(--tv-sidebar-indicator);", bar)
        self.assertNotIn("html.tv-sidebar-collapsed .tv-nav-link.active::before { display: none; }", CSS)  # kept in the rail

    def test_group_labels(self):
        toggle = rule(".tv-nav-group-toggle")
        self.assertIn("letter-spacing: 0;", toggle)
        self.assertIn("font-size: var(--tv-fs-xs);", toggle)
        self.assertNotIn("uppercase", toggle)
        self.assertIn("opacity: 0;", rule('.tv-nav-group-toggle > [class^="icon-"]'))
        self.assertIn('@media (hover: none) { .tv-nav-group-toggle > [class^="icon-"] { opacity: 1; } }', CSS)

    def test_scroll_shading(self):
        body = rule(".tv-sidebar-body")
        self.assertIn("no-repeat local", body)
        self.assertIn("var(--tv-sidebar-shade)", body)


class MarkupUnchangedTests(TestCase):
    def test_current_item_marked_for_assistive_tech(self):
        user = get_user_model().objects.create_user("sb3.manager", password="x-Pass-1234")
        user.groups.add(Group.objects.get(name="Ticket Manager"))
        self.client.force_login(user)
        html = self.client.get(reverse("tickets:ticket_list")).content.decode()
        self.assertRegex(html, r'class="tv-nav-link active" data-nav-tip="Tickets" aria-current="page"')
        self.assertIn('<nav class="tv-sidebar-inner" aria-label="Main">', html)
