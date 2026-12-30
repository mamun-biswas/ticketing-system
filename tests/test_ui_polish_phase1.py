"""UI polish phase 1 (Dec 2026): select menus for short lists, calendar for date fields, switches, status badges, page header.

The behaviour (mouse, keyboard, touch) and the look were checked in a real browser - see POST_PHASE_10_CHANGES section 62.
These tests keep the rules behind it.
"""
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.tickets.models import Ticket
from apps.tickets.templatetags.ticket_tags import status_dot

from .test_ui_refinement_phase1 import CSS, DARK, LIGHT, ratio, token

STATIC = Path(settings.BASE_DIR) / "static" / "js"
SS = (STATIC / "searchable-select.js").read_text(encoding="utf-8")
DATE = (STATIC / "date-picker.js").read_text(encoding="utf-8")
TOUCH = CSS[CSS.rindex("@media (pointer: coarse) {"):]


class SelectMenuTests(SimpleTestCase):
    def test_short_lists_use_the_menu_with_a_mouse_only(self):
        self.assertIn('if (menu && window.matchMedia("(pointer: coarse)").matches) { return; }', SS)
        self.assertIn('document.createElement(menu ? "button" : "input")', SS)

    def test_keyboard(self):
        for part in ('k === " " || k === "Enter"', 'k === "Home" || k === "End"', "function typeAhead(key)", '"Escape"', '"ArrowDown"'):
            self.assertIn(part, SS)

    def test_autosubmit_never_searchable(self):
        self.assertIn('var menu = select.hasAttribute("data-autosubmit") ||', SS)

    def test_vendor_follows_the_assignee_on_screen(self):
        self.assertIn('vendor.dispatchEvent(new Event("tv-select-sync"))', (STATIC / "tickets.js").read_text(encoding="utf-8"))


class CalendarTests(SimpleTestCase):
    def test_native_field_stays(self):
        self.assertIn('input.form-control[type="date"], input.form-control[type="datetime-local"]', DATE)
        self.assertNotRegex(DATE, r"input\.type = ")
        self.assertIn("(pointer: coarse)", DATE)
        self.assertIn(".tv-date .form-control::-webkit-calendar-picker-indicator { display: none; }", CSS)

    def test_aria_and_keyboard(self):
        for part in ('pop.setAttribute("role", "dialog")', 'grid.setAttribute("role", "grid")', '"gridcell"', '"columnheader"', '"aria-selected"',
                     '"PageUp"', '"PageDown"', '"Home"', '"End"', '"Escape"', 'closest(".modal, .dropdown-menu")'):
            self.assertIn(part, DATE)

    def test_limits_and_events(self):
        self.assertIn('cell.getAttribute("aria-disabled") !== "true"', DATE)
        self.assertIn('input.dispatchEvent(new Event("change", {bubbles: true}))', DATE)


class StyleTests(SimpleTestCase):
    def test_switch_track_reaches_three_to_one_when_off(self):
        self.assertGreaterEqual(ratio(token(LIGHT, "--tv-switch-off"), token(LIGHT, "--tv-surface")), 3)
        self.assertGreaterEqual(ratio(token(DARK, "--tv-switch-off"), token(DARK, "--tv-surface")), 3)

    def test_labels_keep_a_gap_and_a_target_size(self):
        self.assertIn(".form-check { display: flex; align-items: flex-start; gap: 10px; min-height: 24px;", CSS)
        self.assertIn(".form-switch .form-check-input { width: 2.75rem; height: 1.5rem;", TOUCH)

    def test_status_badge_uses_the_status_colour(self):
        self.assertIn('.tv-badge-dot[class*="tv-st-"] { color: var(--tv-text); background: color-mix(in srgb, var(--st) 14%, var(--tv-surface));', CSS)
        for value in Ticket.Status.values:
            self.assertIn(f".tv-st-{status_dot(value)} {{ --st:", CSS, value)

    def test_menu_buttons_use_a_chevron(self):
        self.assertIn(".btn.dropdown-toggle::after { content:", CSS)

    def test_press_effect_respects_reduced_motion(self):
        self.assertIn("@media (prefers-reduced-motion: reduce) { .btn:active:not(:disabled) { scale: none; } }", CSS)


class PhoneTests(SimpleTestCase):
    def test_quick_views_scroll_instead_of_overlapping(self):
        self.assertRegex(TOUCH, r"\.tv-segmented a, \.tv-segmented button \{[^}]*flex: none; \}")

    def test_switch_label_stays_one_text(self):
        self.assertNotRegex(TOUCH, r"\.form-check-label \{[^}]*display: flex")


class PageTests(TestCase):
    def test_scripts_are_loaded_and_lists_work_without_them(self):
        user = get_user_model().objects.create_user("polish.manager", password="x-Pass-1234")
        user.groups.add(Group.objects.get(name="Ticket Manager"))
        self.client.force_login(user)
        html = self.client.get(reverse("tickets:ticket_list")).content.decode()
        self.assertIn("js/date-picker", html)
        self.assertIn('<select name="status"', html)  # a real select and a real date field come from the server
        self.assertIn('type="date"', html)
