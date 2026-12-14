"""Visual refinement phase 1 (Dec 2026): tokens and core controls.

Checks the design-system rules that the browser review relies on: text levels are distinct and every text colour still
meets WCAG AA on every surface it is used on (both themes), checkbox outlines reach 3:1 (WCAG 1.4.11), control heights
come from one set of tokens, buttons keep their width while loading, the select arrow follows the theme, ticket status
badges carry their status colour as a dot next to the text, and the touch block still comes last.
Browser verification (7 roles x 375/768/1024/1440 x light/dark, axe-core 4.14.1) is in docs/UI_UX_IMPLEMENTATION_REPORT.md.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.tickets.templatetags.ticket_tags import status_dot

CSS = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")
JS = (Path(settings.BASE_DIR) / "static/js/app.js").read_text(encoding="utf-8")


def block(selector):
    start = CSS.index(selector + " {")
    return CSS[start:CSS.index("\n}", start)]


def rule(selector):
    """The declarations of the first rule that starts with `selector {`."""
    start = CSS.index(selector + " {")
    return CSS[start:CSS.index("}", start)]


def token(text, name):
    return re.search(rf"{re.escape(name)}:\s*(#[0-9a-fA-F]{{6}})", text).group(1)


def lum(hexcolour):
    rgb = [int(hexcolour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    rgb = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]


def ratio(a, b):
    la, lb = lum(a), lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


LIGHT = block(':root, [data-bs-theme="light"]')
DARK = block('[data-bs-theme="dark"]')


class TokenTests(SimpleTestCase):
    def test_text_levels_meet_aa_on_every_surface(self):
        for name, theme in (("light", LIGHT), ("dark", DARK)):
            surfaces = [token(theme, n) for n in ("--tv-surface", "--tv-surface-2", "--tv-page-bg")]
            for text in ("--tv-text", "--tv-text-2", "--tv-text-3"):
                for surface in surfaces:
                    with self.subTest(theme=name, text=text, surface=surface):
                        self.assertGreaterEqual(ratio(token(theme, text), surface), 4.5)

    def test_secondary_and_tertiary_text_are_distinct(self):
        self.assertGreaterEqual(ratio(token(LIGHT, "--tv-text-2"), token(LIGHT, "--tv-text-3")), 1.5)
        self.assertGreaterEqual(ratio(token(DARK, "--tv-text-2"), token(DARK, "--tv-text-3")), 1.3)

    def test_dark_raised_surface_is_lighter_than_the_card(self):
        self.assertGreater(lum(token(DARK, "--tv-surface-2")), lum(token(DARK, "--tv-surface")))
        self.assertGreater(lum(token(DARK, "--tv-surface-hover")), lum(token(DARK, "--tv-surface")))

    def test_checkbox_outline_is_three_to_one(self):
        self.assertGreaterEqual(ratio(token(LIGHT, "--tv-check-border"), token(LIGHT, "--tv-surface")), 3)
        self.assertGreaterEqual(ratio(token(LIGHT, "--tv-check-border"), token(LIGHT, "--tv-surface-2")), 3)
        self.assertGreaterEqual(ratio(token(DARK, "--tv-check-border"), token(DARK, "--tv-surface")), 3)
        self.assertGreaterEqual(ratio(token(DARK, "--tv-check-border"), token(DARK, "--tv-surface-2")), 3)

    def test_new_token_groups(self):
        for name in ("--tv-shadow-xs", "--tv-shadow-md", "--tv-shadow-lg", "--tv-select-chevron", "--tv-btn-highlight", "--tv-btn-press"):
            self.assertIn(name + ":", LIGHT)
            self.assertIn(name + ":", DARK)
        for name in ("--tv-control-h-sm: 32px", "--tv-control-h-lg: 40px", "--tv-dur-1: 120ms", "--tv-ease-out:", "--tv-border-subtle:"):
            self.assertIn(name, LIGHT)
        self.assertIn("--tv-shadow-pop: var(--tv-shadow-md);", LIGHT)


class ControlTests(SimpleTestCase):
    def test_heights_come_from_tokens(self):
        self.assertIn("min-height: var(--tv-control-h);", rule(".btn"))
        self.assertIn("min-height: var(--tv-control-h-sm);", rule(".btn-sm, .btn-group-sm > .btn"))
        self.assertIn("min-height: var(--tv-control-h-lg);", rule(".btn-lg"))
        self.assertIn("min-height: var(--tv-control-h);", rule(".form-control, .form-select"))
        self.assertIn("min-height: var(--tv-control-h-sm);", rule(".tv-page-size .form-select"))
        self.assertNotRegex(CSS[:CSS.rindex("@media (pointer: coarse)")], r"min-height: 30px")

    def test_buttons_have_press_focus_and_loading_without_width_change(self):
        self.assertIn(".btn:focus-visible { outline: 2px solid var(--tv-primary);", CSS)
        self.assertIn("box-shadow: var(--tv-btn-press);", CSS)
        self.assertIn(".btn [data-loading-spinner] { display: none !important; }", CSS)
        self.assertIn(".btn.is-loading > * { visibility: hidden; }", CSS)
        self.assertIn("function markLoading(form, submitter)", JS)
        self.assertIn('b.classList.remove("is-loading")', JS)  # back/forward cache restores the button

    def test_no_raw_hover_colours_in_buttons(self):
        buttons = CSS[CSS.index("/* Buttons (visual refinement phase 1"):CSS.index("/* Forms */")]
        self.assertNotRegex(buttons, r"hover-bg: #")

    def test_select_arrow_follows_the_theme(self):
        self.assertIn("--bs-form-select-bg-img: var(--tv-select-chevron);", rule("\n.form-select"))
        self.assertIn('[data-bs-theme="dark"] .form-select { --bs-form-select-bg-img: var(--tv-select-chevron); }', CSS)

    def test_disabled_and_readonly_differ(self):
        self.assertIn("cursor: not-allowed", CSS[CSS.index(".form-control:disabled, .form-select:disabled"):])
        self.assertIn(".form-control[readonly] { background-color: var(--tv-surface-2); color: var(--tv-text);", CSS)

    def test_clear_button(self):
        self.assertIn('btn.setAttribute("aria-label", "Clear search")', JS)
        self.assertIn(".tv-input-clear", CSS)
        touch = CSS[CSS.rindex("@media (pointer: coarse) {"):]
        self.assertIn(".tv-input-clear { width: 40px; height: 40px;", touch)

    def test_touch_block_still_last(self):
        self.assertGreater(CSS.rindex("@media (pointer: coarse) {"), CSS.index(".tv-input-clear {"))
        self.assertGreater(CSS.rindex("@media (pointer: coarse) {"), CSS.index(".btn.is-loading {"))


class StatusBadgeTests(TestCase):
    def test_status_dot_mapping(self):
        self.assertEqual(status_dot("in_progress"), "progress")
        self.assertEqual(status_dot("new"), "new")
        self.assertEqual(status_dot(""), "closed")

    def test_badge_partial_has_text_and_dot(self):
        html = render_to_string("tickets/_badges.html", {"kind": "status", "value": "in_progress", "label": "In progress"})
        self.assertIn('class="tv-badge tv-badge-dot tv-st-progress tv-badge-info"', html)
        self.assertIn(">In progress<", html)
        html = render_to_string("tickets/_badges.html", {"kind": "priority", "value": "high", "label": "High"})
        self.assertNotIn("tv-badge-dot", html)
        self.assertIn('.tv-badge-dot[class*="tv-st-"]::before { background: var(--st); }', CSS)

    def test_ticket_list_renders(self):
        user = get_user_model().objects.create_user("p1.manager", password="x-Pass-1234")
        user.groups.add(Group.objects.get(name="Ticket Manager"))
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("tickets:ticket_list")).status_code, 200)
