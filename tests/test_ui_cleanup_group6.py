"""UI/UX Group 6 clean-up (audit L1, L2, L5, L6, L8, L9, Dec 2026).

L1 font sizes and small radii come from tokens (the sign-in stub is the documented exception); L2 unused CSS rules are
gone; L5 vendor marks skip legal-form words; L6 e-mail addresses wrap after "@" and before dots; L8 copy button for
the ticket/incident number or link; L9 the ticket list shows search, status, priority and assignee, the rest behind
"More filters" with a count badge.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.dashboard.templatetags.shell_tags import email_wrap, org_initials
from apps.incidents import services as iservices
from apps.tickets import services as ts
from apps.tickets.models import Category
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
CSS = (Path(settings.BASE_DIR) / "static" / "css" / "app.css").read_text(encoding="utf-8")


def make_user(username, role, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, first_name=username.title(),
                                    last_name="Example", **kw)
    user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


class CssCleanupTests(SimpleTestCase):
    def test_font_sizes_use_tokens(self):
        literal = [line.strip()[:80] for line in CSS.splitlines()
                   if re.search(r"font-size:\s*[0-9.]+(px|rem)", line) and "tv-stub" not in line]
        self.assertEqual(literal, [])
        for token in ("--tv-icon-xs", "--tv-icon-md", "--tv-icon-lg", "--tv-fs-title", "--tv-fs-prose", "--tv-radius-xs",
                      "--tv-radius-pill"):
            self.assertIn(token + ":", CSS)
        self.assertIn(".tv-page-title { font-size: var(--tv-fs-title);", CSS)

    def test_small_radii_use_tokens(self):
        self.assertNotRegex(CSS, r"border-radius:\s*(3|4|7|9)px")
        self.assertNotIn("border-radius: 999px", CSS)

    def test_dead_rules_removed(self):
        for cls in ("tv-activity", "tv-comment", "tv-comment-meta", "tv-dl", "tv-file-dl", "tv-logo-light", "tv-mono",
                    "tv-role-chip", "tv-section-title", "tv-sidebar-foot", "tv-skeleton", "tv-stat-value", "tv-timeline"):
            self.assertNotRegex(CSS, r"\." + re.escape(cls) + r"\b", cls)
        self.assertNotIn("tv-shimmer", CSS)
        design = (Path(settings.BASE_DIR) / "docs" / "UI_UX_DESIGN.md").read_text(encoding="utf-8")
        self.assertNotIn("tv-skeleton", design)


class FilterTests(SimpleTestCase):
    def test_org_initials(self):
        cases = {"Demo Softworks Ltd": "DS", "Sample Networks (Pvt.) Ltd.": "SN", "Example Systems PLC": "ES",
                 "Acme Inc.": "AC", "Beta & Co.": "BE", "Co Ltd": "CO", "": "?"}
        for name, expected in cases.items():
            self.assertEqual(org_initials(name), expected, name)

    def test_email_wrap(self):
        self.assertEqual(str(email_wrap("first.last@mail.example.test")),
                         '<span class="tv-email">first.last@<wbr>mail<wbr>.example<wbr>.test</span>')
        self.assertEqual(email_wrap(""), "")
        out = str(email_wrap('<b>"x"@example.test'))
        self.assertNotIn("<b>", out)
        self.assertIn("&lt;b&gt;", out)

    def test_filters_load_in_templates(self):
        html = Template("{% load shell_tags %}{{ v|org_initials }} {{ e|email_wrap }}").render(
            Context({"v": "Demo Softworks Ltd", "e": "a@b.test"}))
        self.assertIn("DS", html)
        self.assertIn("a@<wbr>b<wbr>.test", html)


class PageTests(TestCase):
    def setUp(self):
        self.admin = make_user("ada", "System Administrator")
        self.manager = make_user("mira", "Ticket Manager")
        self.cat = Category.objects.create(name="Example category")

    def test_vendor_mark_skips_suffix(self):
        Vendor.objects.create(name="Demo Softworks Ltd", status="active")
        self.client.force_login(self.admin)
        html = self.client.get(reverse("vendors:vendor_list")).content.decode()
        self.assertIn('<span class="tv-entity-mark" aria-hidden="true">DS</span>', html)

    def test_user_email_wraps(self):
        self.client.force_login(self.admin)
        html = self.client.get(reverse("accounts:user_detail", args=[self.manager.pk])).content.decode()
        self.assertIn("mira@<wbr>example<wbr>.test", html)

    def test_copy_button_on_ticket_and_incident(self):
        t = ts.create_ticket(actor=self.manager, requester=self.manager, title="Example", description="Example.", category=self.cat)
        self.client.force_login(self.manager)
        html = self.client.get(reverse("tickets:ticket_detail", args=[t.pk])).content.decode()
        self.assertIn(f'aria-label="Copy {t.number} or its link"', html)
        self.assertIn(f'data-copy-text="{t.number}"', html)
        self.assertIn("data-copy-link", html)
        self.assertIn("data-copy-status", html)
        i = iservices.declare_incident(actor=self.admin, title="Example outage", description="x")
        self.client.force_login(self.admin)
        html = self.client.get(reverse("incidents:incident_detail", args=[i.pk])).content.decode()
        self.assertIn(f'data-copy-text="{i.number}"', html)

    def test_copy_script_has_http_fallback(self):
        js = (Path(settings.BASE_DIR) / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertIn('document.execCommand("copy")', js)
        self.assertIn("window.isSecureContext", js)


class TicketFilterBarTests(TestCase):
    def setUp(self):
        self.manager = make_user("mira", "Ticket Manager")
        self.cat = Category.objects.create(name="Example category")
        self.client.force_login(self.manager)

    def bar(self, **params):
        html = self.client.get(reverse("tickets:ticket_list"), params).content.decode()
        form = re.search(r'<form method="get" class="tv-filterbar".*?</form>', html, re.S).group(0)
        main = form[:form.index('id="ticketFilterExtra"')]
        extra = form[form.index('id="ticketFilterExtra"'):]
        return form, main, extra

    def test_main_and_extra_filters(self):
        form, main, extra = self.bar()
        for name in ("q", "status", "priority", "assignee"):
            self.assertIn(f'name="{name}"', main, name)
        for name in ("category", "subcategory", "vendor", "department", "created_from", "created_to"):
            self.assertIn(f'name="{name}"', extra, name)
            self.assertNotIn(f'name="{name}"', main, name)
        self.assertIn('aria-controls="ticketFilterExtra"', main)
        self.assertIn('class="tv-filter-extra collapse"', form)  # closed when nothing extra is set
        self.assertNotRegex(main, r"More filters <span")

    def test_badge_counts_extra_filters_and_opens_panel(self):
        form, main, _ = self.bar(category=self.cat.pk, created_from="2026-01-01", created_to="2026-12-31", status="open")
        self.assertIn('More filters <span class="tv-badge tv-badge-planned">2</span>', main)
        self.assertIn('class="tv-filter-extra collapse show"', form)
        self.assertIn('aria-expanded="true" aria-controls="ticketFilterExtra"', main)
