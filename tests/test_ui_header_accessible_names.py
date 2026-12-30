"""Header controls: the accessible name contains the visible text (WCAG 2.5.3 Label in Name; fix, Dec 2026).

axe-core 4.14 reports `label-content-name-mismatch` (no longer experimental) on every page: the brand link, the
notification bell and the account button had an `aria-label` that replaced their visible text (short name + tagline,
the unread count, the avatar initials). Fix: no `aria-label` on these controls; the visible text is part of the name
and the extra words are visually-hidden text inside the control. Text hidden at some widths (user name on phones,
brand name in the collapsed sidebar) is visually hidden, not `display: none`, so it stays in the name. The browser
side (accessible names in Chromium, axe-core with no violations) was checked with Playwright; these tests pin the
markup and CSS.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.notifications.models import Notification
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
ROOT = Path(settings.BASE_DIR)
HIDDEN = '<span class="visually-hidden">'


def element(html, opening_regex, closing):
    """Return the markup from the first tag matching `opening_regex` to the next `closing` tag."""
    m = re.search(opening_regex, html)
    assert m, f"not found: {opening_regex}"
    end = html.index(closing, m.end())
    return html[m.start():end + len(closing)]


def visible_and_hidden(fragment):
    """(text of visually-hidden spans, remaining text) - a simplified view of what a browser shows vs. reads."""
    hidden = "".join(re.findall(r'<span class="visually-hidden">(.*?)</span>', fragment))
    visible = re.sub(r'<span class="visually-hidden">.*?</span>', "", fragment)
    visible = re.sub(r"<[^>]+>", " ", visible)
    return hidden, " ".join(visible.split())


class HeaderAccessibleNameTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("tm", email="tm@example.test", password=PW, first_name="Tara",
                                             last_name="Mann")
        self.user.groups.add(Group.objects.get(name="Ticket Manager"))
        self.client.force_login(self.user)

    def page(self):
        return self.client.get(reverse("dashboard:home")).content.decode()

    def brand(self):
        return element(self.page(), r'<a class="tv-brand"[^>]*>', "</a>")

    def bell(self):
        return element(self.page(), r'<a class="tv-icon-btn tv-bell"[^>]*>', "</a>")

    def user_button(self):
        return element(self.page(), r'<button class="tv-user-btn"[^>]*>', "</button>")

    def test_no_aria_label_overrides_visible_text(self):
        for fragment in (self.brand(), self.bell(), self.user_button()):
            opening = fragment.split(">", 1)[0]
            self.assertNotIn("aria-label", opening, fragment)

    def test_brand_name_is_visible_text_plus_hidden_destination(self):
        brand = self.brand()
        hidden, visible = visible_and_hidden(brand)
        self.assertEqual(visible, "Titas Gas Ticketing System")
        self.assertEqual(hidden, ", dashboard")
        self.assertIn('alt=""', brand)  # the seal is decorative; the text names the link

    def test_bell_without_unread(self):
        hidden, visible = visible_and_hidden(self.bell())
        self.assertEqual(visible, "")
        self.assertEqual(hidden, "Notifications")

    def test_bell_count_is_visible_and_part_of_the_name(self):
        for i in range(3):
            Notification.objects.create(recipient=self.user, title=f"Note {i}")
        bell = self.bell()
        self.assertIn('<span class="tv-count">3</span>', bell)  # not aria-hidden any more
        hidden, visible = visible_and_hidden(bell)
        self.assertEqual(visible, "3")
        self.assertEqual(hidden, "Notifications,  unread")
        self.assertRegex(bell, r'Notifications</span><span class="visually-hidden">, </span>'
                               r'<span class="tv-count">3</span><span class="visually-hidden"> unread</span>')

    def test_bell_caps_the_count(self):
        Notification.objects.bulk_create([Notification(recipient=self.user, title=f"N{i}") for i in range(120)])
        hidden, visible = visible_and_hidden(self.bell())
        self.assertEqual(visible, "99+")

    def test_account_button_name_contains_initials_name_and_role(self):  # full name since 29 Dec 2026 (was the sign-in name)
        button = self.user_button()
        self.assertIn('<span class="tv-avatar">TM</span>', button)  # initials are visible, so they are in the name
        self.assertIn('<span class="tv-user-name">Tara Mann</span>', button)
        hidden, visible = visible_and_hidden(button)
        self.assertEqual(visible, "TM Tara Mann Ticket Manager")
        self.assertEqual(hidden, ", account menu")

    def test_vendor_user_header(self):
        vendor = Vendor.objects.create(name="Acme Software", status="active")
        va = User.objects.create_user("va", email="va@example.test", password=PW, vendor=vendor)
        va.groups.add(Group.objects.get(name="Vendor User"))
        self.client.force_login(va)
        html = self.page()
        hidden, visible = visible_and_hidden(self.user_button())
        self.assertEqual((visible, hidden), ("VA va Acme Software", ", account menu"))  # no full name: the sign-in name
        self.assertNotIn('aria-label="Account menu', html)


class HeaderCssTests(TestCase):
    css = (ROOT / "static/css/app.css").read_text(encoding="utf-8")

    def rule(self, selector_regex):
        m = re.search(selector_regex + r"\s*\{([^}]*)\}", self.css)
        self.assertIsNotNone(m, selector_regex)
        return m.group(1)

    def test_user_name_is_visually_hidden_on_phones_not_removed(self):
        block = self.css[self.css.index("@media (max-width: 767.98px) {\n  .tv-user-id {"):]  # name and second line
        body = re.match(r"[^{]*\{\s*\.tv-user-id\s*\{([^}]*)\}", block).group(1)
        self.assertIn("clip: rect(0, 0, 0, 0)", body)
        self.assertNotIn("display: none", body)
        self.assertTrue(block.startswith("@media (max-width: 767.98px)"))

    def test_collapsed_sidebar_keeps_brand_name_in_accessibility_tree(self):
        body = self.rule(r"html\.tv-sidebar-collapsed \.tv-brand-name")
        self.assertIn("clip: rect(0, 0, 0, 0)", body)
        self.assertNotIn("display: none", body)
        hidden_list = re.search(r"([^{}]*)\{ display: none; \}", self.css[self.css.index("html.tv-sidebar-collapsed .tv-nav-text"):])
        self.assertNotIn("tv-brand-name", hidden_list.group(1))

    def test_template_has_no_display_none_on_header_text(self):
        base = (ROOT / "templates/layout/base.html").read_text(encoding="utf-8")
        self.assertNotIn('<span class="d-none d-md-inline">{{ request.user.get_username }}</span>', base)


class QualityGateDocTests(TestCase):
    def test_axe_version_is_recorded(self):
        doc = (ROOT / "docs/UI_UX_DESIGN.md").read_text(encoding="utf-8")
        section = doc[doc.index("## 6."):doc.index("## 7.")]
        self.assertIn("axe-core 4.14", section)
        self.assertIn("label-content-name-mismatch", section)
