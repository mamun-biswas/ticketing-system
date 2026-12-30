"""UI polish phase 6 (Dec 2026): overviews - dashboard, SLA overview, reports, knowledge base, system status.

Look and behaviour were checked in a real browser - see POST_PHASE_10_CHANGES section 67.
"""
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department
from apps.reports.base import Column
from apps.reports.templatetags.report_tags import by_label, has_column, status_value
from apps.tickets.models import Category, Ticket, TicketHistory
from apps.vendors.models import Vendor

from .test_ui_refinement_phase1 import CSS

CHARTS = (Path(settings.BASE_DIR) / "static/js/charts.js").read_text(encoding="utf-8")


def rule(selector):
    match = re.search(r"^\s*" + re.escape(selector) + r" \{([^}]*)\}", CSS, re.M)
    assert match, selector
    return match.group(1)


class OverviewStyleTests(SimpleTestCase):
    def test_messages_are_light_cards(self):
        for kind in ("danger", "warn", "info"):
            self.assertIn("var(--tv-surface)", rule(f".tv-callout-{kind}"))
            self.assertIn("color: var(--tv-text)", rule(f".tv-callout-{kind}"))

    def test_hot_figures_have_no_thick_edge(self):
        self.assertNotRegex(CSS, r"\.tv-(sla|sev)-kpi[^{]*\{[^}]*border-top")
        self.assertIn("var(--tv-danger-text)", rule(".tv-sla-kpi.is-hot .tv-kpi-value"))

    def test_row_name_stays_in_view_in_wide_report_tables(self):
        self.assertIn("position: sticky; left: 0;",
                      rule(".tv-table-sticky:not(.tv-fits) > .tv-report-table > :not(caption) > * > *:first-child"))

    def test_round_chart_writes_its_legend_as_text(self):
        self.assertIn("display: datasets.length > 1 && !round", CHARTS)
        self.assertIn("[data-chart-legend]", CHARTS)
        self.assertNotIn("innerHTML", CHARTS)

    def test_report_tags(self):
        columns = [Column("Ticket", "link"), Column("Resolution time", "hours")]
        self.assertEqual(by_label([("TKT-1", 1), 2.5], columns), {"ticket": ("TKT-1", 1), "resolution_time": 2.5})
        self.assertTrue(has_column(columns, "Ticket"))
        self.assertFalse(has_column(columns, "SLA"))
        for status in Ticket.Status:
            self.assertEqual(status_value(status.label), status.value)
        self.assertEqual(status_value("Unknown"), "")


class OverviewPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin = User.objects.create_superuser("p6admin", "p6admin@example.test", "Example-Pass-1!")
        department = Department.objects.create(name="Example Metering", code="EXM")
        cls.person = User.objects.create_user("p6person", "p6person@example.test", "Example-Pass-1!", first_name="Rina",
                                              last_name="Example", department=department)
        cls.person.groups.add(Group.objects.get(name="Requester"))
        cls.vendor = Vendor.objects.create(name="Example Systems Ltd")
        category = Category.objects.create(name="Example category")
        sub = Category.objects.create(name="Example detail", parent=category)
        cls.ticket = Ticket.objects.create(number="TKT-2030-000911", title="Example <b>ticket</b>", description="Example",
                                           category=category, subcategory=sub, requester=cls.person, created_by=cls.person,
                                           vendor=cls.vendor, status="resolved", priority="high", resolved_at=timezone.now())

    def get(self, name, *args, user=None, **query):
        self.client.force_login(user or self.admin)
        response = self.client.get(reverse(name, args=args), query)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_ticket_report_shows_every_fact_of_the_export(self):
        html = self.get("reports:detail", "tickets")
        table = html[html.index("tv-table-fit"):]
        table = table[:table.index("</table>")]
        for text in ("TKT-2030-000911", "Example &lt;b&gt;ticket&lt;/b&gt;", "Example category › Example detail", "High", "Resolved",
                     "Rina Example", "Example Metering", "Unassigned", "Example Systems Ltd", ">SLA<", "Created", "after "):
            self.assertIn(text, table, text)
        self.assertIn("tv-st-resolved", table)
        self.assertNotIn("{%", html)
        self.assertNotIn("The ticket list of the ticket report", html)  # template comments stay in the template

    def test_ring_and_its_table_stand_together(self):
        html = self.get("reports:detail", "tickets")
        self.assertEqual(html.count("data-chart-legend"), 1)
        self.assertEqual(html.count("data-chart-total"), 1)
        numbers = re.findall(r'id="section-(\d+)"', html)
        self.assertEqual(numbers, [str(i + 1) for i in range(len(numbers))])  # every section once, in order
        self.assertGreater(len(numbers), 2)

    def test_one_status_shows_bars_and_all_sections(self):
        html = self.get("reports:detail", "tickets", status="resolved")
        self.assertNotIn("data-chart-legend", html)
        self.assertIn('id="section-1"', html)
        self.assertIn("TKT-2030-000911", html)

    def test_dashboard_activity_uses_plain_sentences(self):
        TicketHistory.objects.create(ticket=self.ticket, actor=None, actor_username="system", field="sla", new_value="Resolution SLA breached")
        html = self.get("dashboard:home")
        feed = html[html.index('<ol class="tv-feed">'):]
        feed = feed[:feed.index("</ol>")]
        self.assertIn("<strong>System</strong> Resolution SLA breached", feed)
        self.assertNotIn("changed sla", feed)

    def test_dashboard_hides_what_a_requester_may_not_see(self):
        for field in ("knowledge", "incident", "sla"):
            TicketHistory.objects.create(ticket=self.ticket, actor=self.admin, field=field, new_value=f"Example {field} fact")
        ticket_page = self.get("tickets:ticket_detail", self.ticket.pk, user=self.person)
        dashboard = self.get("dashboard:home", user=self.person)
        for field in ("knowledge", "incident", "sla"):
            self.assertEqual(f"Example {field} fact" in dashboard, f"Example {field} fact" in ticket_page, field)
        self.assertNotIn("Vendor-wise tickets", dashboard)

    def test_sla_overview(self):
        html = self.get("sla:overview")
        self.assertIn("tv-compliance", html)
        self.assertIn("the bars show how many of them met the target", html)

    def test_system_status_is_only_red_when_something_must_be_fixed(self):
        def strip(state):
            check = SimpleNamespace(area="Security", state=state, title="Example", detail="Example detail")
            with patch("apps.operations.views.services.configuration_checks", return_value=[check]):
                html = self.get("operations:status")
            start = html.index('aria-label="Summary of checks"')
            return html[start:html.index("</section>", start)]

        self.assertNotIn("tv-stat-danger", strip("ok"))
        self.assertNotIn("tv-stat-warn", strip("ok"))
        self.assertIn("tv-stat-danger", strip("fail"))
        self.assertIn("tv-stat-warn", strip("warn"))
