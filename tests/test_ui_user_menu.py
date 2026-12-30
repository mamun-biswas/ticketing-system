"""Account menu in the top bar (Dec 2026, owner request: smoother and more modern).

Cause of the jerky opening: the shared dropdown animation animated `transform`, which replaced the inline transform
Popper uses to place the menu, so the menu appeared over the button and jumped below it when the animation ended.
Now the keyframes animate `translate` (composes with Popper), and the account menu is positioned by CSS
(data-bs-display="static"), always rendered but hidden with visibility, so it fades/scales in place and fades out.
Browser checks (open/close, keyboard, links, sign out, axe at 375/768/1024/1440 light and dark) are in the change notes.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.dashboard.templatetags import shell_tags
from apps.vendors.models import Vendor

CSS = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")
User = get_user_model()


class AccountMenuMarkupTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("menu.user", email="menu.user@example.test", password="x-Pass-1234",
                                             first_name="Mina", last_name="Example")
        self.user.groups.add(Group.objects.get(name="Ticket Manager"), Group.objects.get(name="Auditor"))
        self.client.force_login(self.user)

    def menu(self):
        html = self.client.get(reverse("dashboard:home")).content.decode()
        start = html.index('<div class="dropdown tv-user">')
        return html[start:html.index("</ul>", start)]

    def test_button_and_menu(self):
        m = self.menu()
        self.assertIn('data-bs-display="static"', m)
        self.assertIn('aria-haspopup="menu"', m)
        self.assertIn('aria-expanded="false"', m)
        self.assertIn("tv-user-menu", m)
        self.assertIn("tv-user-chevron", m)
        # Full name and role instead of the sign-in name (owner request, 29 Dec 2026); the visible text is in the name.
        button = " ".join(re.sub(r"<[^>]+>", " ", m[:m.index("</button>")]).split())
        self.assertEqual(button, "ME Mina Example Auditor , account menu")

    def button_line(self, user):
        self.client.force_login(user)
        found = re.search(r'<span class="tv-user-sub">([^<]*)</span>', self.menu())
        return found and found.group(1)

    def test_second_line_is_vendor_then_designation_then_role(self):
        self.assertEqual(self.button_line(self.user), "Auditor")
        self.user.designation = "Deputy Manager"
        self.user.save()
        self.assertEqual(self.button_line(self.user), "Deputy Manager")
        vendor = Vendor.objects.create(name="Acme Software", status="active")
        person = User.objects.create_user("vendor.line", password="x-Pass-1234", vendor=vendor, designation="Engineer")
        self.assertEqual(self.button_line(person), "Acme Software")
        self.assertIsNone(self.button_line(User.objects.create_user("plain", password="x-Pass-1234")))

    def test_card_shows_designation_and_user_name(self):
        self.user.designation = "Deputy <Manager>"
        self.user.save()
        m = self.menu()
        self.assertIn('<div class="tv-user-card-post">Deputy &lt;Manager&gt;</div>', m)
        self.assertIn("<dt>User name</dt><dd>menu.user</dd>", m)
        self.assertIn("<dt>Roles</dt>", m)
        self.assertNotIn("<dt>Vendor</dt>", m)

    def test_card_shows_name_email_and_each_role(self):
        m = self.menu()
        self.assertIn("Mina Example", m)
        self.assertIn("menu.user@<wbr>example<wbr>.test", m)  # wraps at "@" and "." instead of being cut off
        self.assertIn('<span class="tv-user-tag">Auditor</span>', m)
        self.assertIn('<span class="tv-user-tag">Ticket Manager</span>', m)
        self.assertNotIn("is-vendor", m)

    def test_links_and_sign_out_kept(self):
        m = self.menu()
        for url in (reverse("accounts:profile"), reverse("accounts:password_change"), reverse("notifications:settings"),
                    reverse("accounts:logout")):
            self.assertIn(url, m)
        self.assertIn("data-shortcuts-open", m)
        self.assertIn('method="post"', m)
        self.assertEqual(m.count('class="dropdown-item'), 5)

    def test_vendor_user_sees_vendor_name(self):
        vendor = Vendor.objects.create(name="Acme Software", status="active")
        vu = User.objects.create_user("vendor.menu", email="vm@example.test", password="x-Pass-1234", vendor=vendor)
        vu.groups.add(Group.objects.get(name="Vendor User"))
        self.client.force_login(vu)
        m = self.menu()
        self.assertIn("tv-user-tag is-vendor", m)
        self.assertIn("Acme Software", m)

    def test_role_list_filter(self):
        self.assertEqual(shell_tags.role_list(self.user), ["Auditor", "Ticket Manager"])
        bare = User.objects.create_user("bare", password="x-Pass-1234")
        self.assertEqual(shell_tags.role_list(bare), [])
        bare.is_superuser = True
        self.assertEqual(shell_tags.role_list(bare), ["Administrator"])


class AccountMenuCssTests(TestCase):
    def test_shared_dropdown_animation_does_not_override_popper_transform(self):
        frames = re.search(r"@keyframes tv-pop \{(.*)\}", CSS).group(1)
        self.assertIn("translate:", frames)
        self.assertNotIn("transform", frames)

    def test_menu_is_hidden_with_visibility_and_shown_with_show(self):
        closed = re.search(r"\.tv-topbar \.tv-user-menu\.dropdown-menu \{([^}]*)\}", CSS).group(1)
        for rule in ("display: block", "visibility: hidden", "opacity: 0", "pointer-events: none", "right: 0", "animation: none"):
            self.assertIn(rule, closed)
        opened = re.search(r"\.tv-topbar \.tv-user-menu\.dropdown-menu\.show \{([^}]*)\}", CSS).group(1)
        for rule in ("visibility: visible", "opacity: 1", "pointer-events: auto"):
            self.assertIn(rule, opened)

    def test_reduced_motion_and_chevron(self):
        self.assertIn(".tv-user-btn[aria-expanded=\"true\"] .tv-user-chevron { rotate: 180deg; }", CSS)
        block = CSS[CSS.index(".tv-user-foot"):]
        self.assertIn("@media (prefers-reduced-motion: reduce)", block[:600])

    def test_touch_block_still_last(self):
        self.assertGreater(CSS.rindex("@media (pointer: coarse) {"), CSS.index(".tv-user-menu"))
