"""UI polish phase 2 (Dec 2026): the frame - messages, top bar, breadcrumb, sidebar, account menu, command palette,
shortcut list, dialogs and the notifications page.

Behaviour and look were checked in a real browser - see POST_PHASE_10_CHANGES section 63. These tests keep the rules behind it.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.notifications.models import EventType, Notification

from .test_ui_refinement_phase1 import CSS

BASE = Path(settings.BASE_DIR)
JS = (BASE / "static" / "js" / "app.js").read_text(encoding="utf-8")


class MessageTests(SimpleTestCase):
    def test_centred_below_the_top_bar(self):
        rule = re.search(r"\n\.tv-toast-area \{([^}]*)\}", CSS).group(1)
        self.assertIn("align-items: center;", rule)
        self.assertIn("var(--tv-topbar-height)", rule)
        self.assertIn(".tv-main ~ .tv-toast-area { left: var(--tv-sidebar-width); }", CSS)
        self.assertIn("html.tv-sidebar-collapsed .tv-main ~ .tv-toast-area { left: var(--tv-sidebar-collapsed); }", CSS)

    def test_at_the_bottom_on_tablets_and_phones(self):
        self.assertRegex(CSS, r"@media \(max-width: 991\.98px\) \{[^\n]*\n  \.tv-toast-area \{ top: auto !important; bottom: 0;")


class BreadcrumbTests(SimpleTestCase):
    def test_separator_has_a_fallback_and_is_silent(self):
        self.assertIn('content: "\\e073"; content: "\\e073" / "";', CSS)

    def test_phones_show_the_parent_as_the_way_back(self):
        self.assertIn(".tv-crumbs:has(li:nth-child(3)) li:nth-last-child(2) { display: flex; }", CSS)
        self.assertIn(".tv-crumbs:has(li:nth-child(3)) li:last-child { display: none; }", CSS)


class DialogTests(SimpleTestCase):
    def test_question_lines_up_with_the_title(self):
        self.assertIn("#tvConfirmModal .modal-body { padding-left: calc(var(--sp-5) + 36px + var(--sp-3));", CSS)

    def test_close_button_size_on_touch(self):
        self.assertIn(".modal-header .btn-close { width: 2.5rem; height: 2.5rem; }", CSS[CSS.rindex("@media (pointer: coarse) {"):])


class PaletteTests(SimpleTestCase):
    def test_typed_letters_are_marked_from_text_nodes(self):
        fn = JS[JS.index("function mark(el, text, term)"):]
        fn = fn[:fn.index("\n    }")]
        self.assertIn('document.createElement("mark")', fn)
        self.assertNotIn("innerHTML", fn)

    def test_mac_key_in_the_shortcut_list(self):
        self.assertIn('"[data-kbd-ctrl], [data-kbd-ctrl-text]"', JS)


class FramePageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("frame.manager", password="x-Pass-1234")
        self.user.groups.add(Group.objects.get(name="Ticket Manager"))
        self.client.force_login(self.user)

    def html(self, url, **data):
        return self.client.get(url, data).content.decode()

    def note(self, **kwargs):
        return Notification.objects.create(recipient=self.user, **{
            "event_type": EventType.TICKET_ASSIGNED, "title": "TKT-2026-000001 was assigned to you", "message": "Example text",
            "link": "/tickets/", **kwargs})

    def test_group_with_its_own_name_shows_no_label(self):
        html = self.html(reverse("dashboard:home"))
        self.assertIn('<li class="tv-nav-group tv-nav-solo" data-nav-group="reports"', html)
        self.assertIn('<li class="tv-nav-group" data-nav-group="tickets"', html)
        self.assertIn(".tv-nav-group.tv-nav-solo.is-collapsed .tv-nav-sub { display: block; }", CSS)  # folded earlier: still reachable

    def test_palette_button_icon_per_width(self):
        html = self.html(reverse("dashboard:home"))
        self.assertIn('icon-command d-none d-lg-inline', html)
        self.assertIn('icon-search d-lg-none', html)

    def test_shortcut_list_headings_stay_for_screen_readers(self):
        html = self.html(reverse("dashboard:home"))
        self.assertIn('<thead class="visually-hidden"><tr><th scope="col">What it does</th><th scope="col">Keys</th></tr></thead>', html)
        self.assertIn("<td>Dashboard</td><td><kbd>g</kbd> then <kbd>d</kbd></td>", html)

    def test_bell_marked_on_its_page_only(self):
        marked = 'title="Notifications" aria-current="page"'
        self.assertIn(marked, self.html(reverse("notifications:list")))
        self.assertNotIn(marked, self.html(reverse("dashboard:home")))

    def test_notification_row(self):
        n = self.note()
        html = self.html(reverse("notifications:list"))
        self.assertIn(f'<a href="{reverse("notifications:open", args=[n.pk])}">TKT-2026-000001 was assigned to you</a>', html)
        self.assertIn('<time class="tv-notif-time"', html)
        self.assertIn('<div class="tv-notif-type">Ticket assigned</div>', html)
        self.assertIn("Unread: ", html)
        self.assertIn("tv-notif-title a::after", CSS)

    def test_mark_read_only_for_unread(self):
        n = self.note()
        url = reverse("notifications:read", args=[n.pk])
        self.assertIn(url, self.html(reverse("notifications:list")))
        self.client.post(url)
        html = self.html(reverse("notifications:list"))
        self.assertNotIn(url, html)
        self.assertNotIn("is-unread", html)

    def test_notification_without_link_is_plain_text(self):
        self.note(link="", title="Example notice")
        html = self.html(reverse("notifications:list"))
        self.assertNotIn(">Example notice</a>", html)
        self.assertIn("Example notice", html)

    def test_days_are_headings_of_their_section(self):
        self.note()
        self.assertRegex(self.html(reverse("notifications:list")),
                         r'<section class="tv-notif-day" aria-labelledby="day1">\s*<h2 class="tv-day-title" id="day1">Today</h2>')

    def test_empty_states_kept(self):
        self.assertIn("You have no notifications.", self.html(reverse("notifications:list")))
        self.assertIn("You're all caught up.", self.html(reverse("notifications:list"), unread=1))
