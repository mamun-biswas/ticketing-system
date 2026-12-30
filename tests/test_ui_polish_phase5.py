"""UI polish phase 5 (Dec 2026): detail pages - ticket, incident, vendor, contract, article, user, role, SLA.

Look and behaviour were checked in a real browser - see POST_PHASE_10_CHANGES section 66.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.incidents.models import Incident
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

from .test_ui_refinement_phase1 import CSS

TEMPLATES = Path(settings.BASE_DIR) / "templates"
JS = (Path(settings.BASE_DIR) / "static/js/app.js").read_text(encoding="utf-8")


def rule(selector):
    match = re.search(r"^\s*" + re.escape(selector) + r" \{([^}]*)\}", CSS, re.M)
    assert match, selector
    return match.group(1)


def tpl(name):
    return (TEMPLATES / name).read_text(encoding="utf-8")


class DetailStyleTests(SimpleTestCase):
    def test_link_fields_fill_the_row(self):
        self.assertIn("flex: 1 1 150px", rule(".tv-inline-form > .tv-ss, .tv-inline-form > .tv-input-icon"))

    def test_no_solid_blocks_or_thick_edges(self):
        for selector in (".tv-resolution", ".tv-impact"):
            self.assertNotIn("border-left", rule(selector))
            self.assertNotRegex(rule(selector), r"background: var\(--tv-(success|warning)-soft\)")

    def test_internal_note_is_still_marked(self):
        self.assertIn("var(--tv-warning-soft)", rule(".tv-stream-msg.is-note .tv-msg"))
        self.assertIn("var(--tv-warning)", rule(".tv-stream-msg.is-note .tv-msg"))
        self.assertIn('<i class="icon-lock" aria-hidden="true"></i> Internal note</span>', tpl("tickets/ticket_detail.html"))

    def test_one_side_padding_per_card(self):
        self.assertIn("--card-x: var(--sp-5)", rule(".tv-card"))
        for selector in (".tv-linklist > li", ".tv-inline-form", ".tv-props dt, .tv-props dd", ".tv-card-foot", ".tv-stream"):
            self.assertIn("var(--card-x", rule(selector), selector)

    def test_section_name_in_the_path_is_not_cut(self):
        self.assertIn("flex-shrink: 0", rule(".tv-crumbs li:nth-child(2):not(:first-child):not(:last-child)"))

    def test_tables_use_the_fitting_layout(self):
        self.assertIn("tv-table-fit", tpl("vendors/vendor_detail.html"))
        policy = tpl("sla/policy_detail.html")
        self.assertIn("tv-table-fit", policy)
        # the state of a rule is always shown: as a column on wide screens, as a badge beside the target on smaller ones
        self.assertIn('class="tv-c-state tv-from-1440"', policy)
        self.assertIn("tv-badge-inactive tv-until-1440", policy)

    def test_long_code_lines_scroll_by_keyboard(self):
        self.assertIn('".table-responsive, .kb-body pre"', JS)

    def test_empty_state_variants(self):
        context = {"icon": "icon-link", "message": "Nothing yet."}
        normal = render_to_string("components/empty_state.html", context)
        self.assertIn('<div class="tv-empty" role="status">', normal)
        self.assertIn('<div class="tv-empty tv-empty-sm" role="status">',
                      render_to_string("components/empty_state.html", {**context, "compact": True}))


class DetailPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin = User.objects.create_superuser("p5admin", "p5admin@example.test", "Example-Pass-1!")
        cls.person = User.objects.create_user("p5person", "p5person@example.test", "Example-Pass-1!")
        cls.person.groups.add(Group.objects.get(name="Requester"))
        cls.auditor = User.objects.create_user("p5auditor", "p5auditor@example.test", "Example-Pass-1!")
        cls.auditor.groups.add(Group.objects.get(name="Auditor"))
        cls.vendor = Vendor.objects.create(name="Example Systems Ltd")
        category = Category.objects.create(name="Example category")
        cls.ticket = Ticket.objects.create(number="TKT-2030-000901", title="Example ticket", description="Example",
                                           category=category, requester=cls.person, created_by=cls.person)
        cls.incident = Incident.objects.create(number="INC-2030-000901", title="Example incident", description="Example",
                                               reported_by=cls.admin, resolution_notes="Example notes", root_cause="Example cause")

    def page(self, name, pk, user=None):
        self.client.force_login(user or self.admin)
        response = self.client.get(reverse(name, args=[pk]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def assertLinksHaveTargets(self, html):
        nav = html[html.index('aria-label="Sections on this page"'):]
        links = re.findall(r'href="#([^"]+)"', nav[:nav.index("</nav>")])
        self.assertTrue(links)
        for target in links:
            self.assertEqual(html.count(f'id="{target}"'), 1, target)
        return links

    def test_ticket(self):
        html = self.page("tickets:ticket_detail", self.ticket.pk)
        self.assertEqual(self.assertLinksHaveTargets(html), ["activityCard", "details", "changeStatus"])
        self.assertIn('aria-controls="assignPanel" aria-label="Change assignee or vendor"', html)

    def test_controls_follow_the_role(self):
        html = self.page("tickets:ticket_detail", self.ticket.pk, self.person)
        self.assertNotIn("assignPanel", html)  # a requester may close the own ticket, but not assign it
        self.assertIn("changeStatus", self.assertLinksHaveTargets(html))
        html = self.page("tickets:ticket_detail", self.ticket.pk, self.auditor)
        self.assertNotIn("assignPanel", html)
        self.assertEqual(self.assertLinksHaveTargets(html), ["activityCard", "details"])  # read-only role

    def test_incident(self):
        html = self.page("incidents:incident_detail", self.incident.pk)
        self.assertLinksHaveTargets(html)
        self.assertIn('aria-label="Change owner or vendor"', html)
        self.assertEqual(html.count('class="tv-resolution-part"'), 2)  # an empty part is left out
        self.assertIn("tv-empty tv-empty-sm", html)

    def test_vendor_empty_cards_are_compact(self):
        html = self.page("vendors:vendor_detail", self.vendor.pk)
        self.assertNotIn('class="tv-empty"', html)
        self.assertIn("No contracts recorded.", html)
        self.assertIn("No documents uploaded.", html)

    def test_user_page_without_history(self):
        html = self.page("accounts:user_detail", self.person.pk)
        self.assertIn("No recorded activity yet.", html)
        self.assertNotIn('class="tv-empty"', html)
