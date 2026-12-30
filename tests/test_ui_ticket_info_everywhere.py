"""UI/UX Group 2 (Dec 2026): ticket information is never lost on small screens and the SLA state is in the header.

H4 - on phones the ticket list hid the SLA and Assignee columns: the facts now appear under the title (`.tv-row-meta`)
up to the width where the columns appear; the SLA badge only when it needs attention (at risk, breached, paused) and
only for people who may see SLAs. The incident list shows the owner the same way.
M4 - the ticket record header shows the most urgent SLA fact (`sla_tags.ticket_sla_chip`, same evaluation as the
Service level panel) and links to the panel (`#slaPanel`).
M3 - the ticket and incident lists use the shared `components/sort_th.html` and `components/table_foot.html`
(pagination now accepts `target`, dimming the table while the next page loads) instead of hand-written copies.
"""
import datetime
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.sla import services as sla_services
from apps.sla.models import TicketSLA
from apps.sla.services import MetricStatus, SLAStatus
from apps.tickets import services as ticket_services
from apps.tickets.models import Category, Ticket

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW,
                                    first_name=username.title(), last_name="Example")
    user.groups.add(Group.objects.get(name=role))
    return user


def metric(kind, state, due_minutes=None, done=False):
    due = timezone.now() + datetime.timedelta(minutes=due_minutes) if due_minutes is not None else None
    return MetricStatus(kind=kind, state=state, target_minutes=120, elapsed_seconds=0, percent=0, due_at=due,
                        completed_at=timezone.now() if done else None)


class Base(TestCase):
    def setUp(self):
        self.manager = make_user("mira", "Ticket Manager")
        self.support = make_user("sami", "Support Staff")
        self.requester = make_user("rafi", "Requester")
        self.cat = Category.objects.create(name="Example category")
        self.ticket = ticket_services.create_ticket(actor=self.requester, requester=self.requester, title="Printer jam",
                                                    description="Example.", category=self.cat,
                                                    priority=Ticket.Priority.HIGH)

    def page(self, user, url):
        self.client.force_login(user)
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        return r.content.decode()


class RowMetaTests(Base):
    def row_meta(self, html):
        return re.findall(r'<div class="tv-row-meta d-(?:lg|md)-none">(.*?)</div>', html, re.S)

    def test_assignee_shown_under_the_title(self):
        html = self.page(self.manager, reverse("tickets:ticket_list"))
        self.assertIn("Unassigned", self.row_meta(html)[0])
        Ticket.objects.filter(pk=self.ticket.pk).update(assignee=self.support)
        meta = self.row_meta(self.page(self.manager, reverse("tickets:ticket_list")))[0]
        self.assertIn('<span class="visually-hidden">Assignee: </span>Sami Example', meta)

    def list_state(self, state):
        """The list shows the exact state (`list_states`) since phase G5, Dec 2026; before `quick_state`."""
        record = TicketSLA.objects.get(ticket=self.ticket)
        return mock.patch.object(sla_services, "list_states", return_value={self.ticket.pk: (record, state)})

    def test_sla_badge_only_when_it_needs_attention(self):
        self.assertTrue(TicketSLA.objects.filter(ticket=self.ticket).exists())
        for state, label, shown in (("running", "On track", False), ("met", "Met", False), ("at_risk", "At risk", True),
                                    ("breached", "Breached", True), ("paused", "Paused", True)):
            with self.list_state(state):
                meta = self.row_meta(self.page(self.manager, reverse("tickets:ticket_list")))[0]
            self.assertEqual(label in meta, shown, state)
            if shown:
                self.assertIn('<span class="d-md-none"><span class="visually-hidden">Service level: </span>', meta)

    def test_no_sla_for_people_without_sla_access(self):
        with self.list_state("breached"):
            html = self.page(self.requester, reverse("tickets:ticket_list"))
        meta = self.row_meta(html)[0]
        self.assertNotIn("Breached", meta)
        self.assertNotIn("Service level", meta)

    def test_incident_owner_shown_under_the_title(self):
        from apps.incidents import services as incident_services
        from apps.incidents.models import Incident

        incident_services.declare_incident(actor=self.manager, title="Outage", description="Example.",
                                           severity=Incident.Severity.SEV3, affected_service="Mail", vendor=None,
                                           owner=self.support, tickets=[])
        html = self.page(self.manager, reverse("incidents:incident_list"))
        self.assertIn('<span class="visually-hidden">Owner: </span>Sami Example', html)


class HeaderChipTests(Base):
    def chip(self, status=None, user=None):
        if status is None:
            html = self.page(user or self.manager, reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        else:
            with mock.patch.object(sla_services, "evaluate", return_value=status):
                html = self.page(user or self.manager, reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        m = re.search(r'<a class="tv-sla-chip" href="#slaPanel"><span class="tv-badge tv-badge-(\w+)">.*?'
                      r'<span class="visually-hidden">Service level: </span>(.*?)</span></a>', html, re.S)
        return (m.group(1), m.group(2)) if m else None, html

    def test_breached(self):
        (kind, text), html = self.chip(SLAStatus(metric("response", "breached", -30), metric("resolution", "running", 300)))
        self.assertEqual((kind, text), ("danger", "First response breached"))
        self.assertIn('id="slaPanel"', html)  # the panel the chip links to
        self.assertLess(html.index("tv-sla-chip"), html.index("tv-meta-sep"))  # in the header meta line

    def test_most_urgent_open_target_wins(self):
        (kind, text), _ = self.chip(SLAStatus(metric("response", "met", done=True), metric("resolution", "at_risk", 95)))
        self.assertEqual(kind, "warning")
        self.assertRegex(text, r"^Resolution due in 1 h 3[45] min$")  # whole minutes left, rounded down

    def test_running_far_away_shows_the_date(self):
        status = SLAStatus(metric("response", "met", done=True), metric("resolution", "running", 3 * 24 * 60))
        (kind, text), _ = self.chip(status)
        self.assertEqual(kind, "info")
        self.assertRegex(text, r"^Resolution due \d{2} \w{3}, \d{2}:\d{2}$")

    def test_paused_and_met(self):
        (kind, text), _ = self.chip(SLAStatus(metric("response", "met", done=True), metric("resolution", "paused", 60),
                                              is_paused=True))
        self.assertEqual((kind, text), ("inactive", "SLA clock paused"))
        (kind, text), _ = self.chip(SLAStatus(metric("response", "met", done=True), metric("resolution", "met", done=True)))
        self.assertEqual((kind, text), ("done", "SLA met"))
        (kind, text), _ = self.chip(SLAStatus(metric("response", "met_late", done=True), metric("resolution", "met", done=True)))
        self.assertEqual((kind, text), ("danger", "SLA met late"))

    def test_breach_is_not_hidden_by_a_pause(self):
        (kind, text), _ = self.chip(SLAStatus(metric("response", "breached", -5), metric("resolution", "paused", 60),
                                              is_paused=True))
        self.assertEqual((kind, text), ("danger", "First response breached"))

    def test_no_chip_without_sla_access_or_sla(self):
        chip, _ = self.chip(user=self.requester)
        self.assertIsNone(chip)
        TicketSLA.objects.filter(ticket=self.ticket).delete()
        chip, _ = self.chip()
        self.assertIsNone(chip)

    def test_real_evaluation_matches_the_panel(self):
        (kind, text), html = self.chip()
        self.assertEqual(kind, "info")
        self.assertTrue(text.startswith("First response due"), text)
        self.assertIn("First response", html[html.index('id="slaPanel"'):])


class SharedTableComponentTests(Base):
    def test_ticket_list_uses_the_shared_components(self):
        for i in range(25):
            ticket_services.create_ticket(actor=self.requester, requester=self.requester, title=f"Example {i}",
                                          description="Example.", category=self.cat)
        html = self.page(self.manager, reverse("tickets:ticket_list") + "?sort=-number")
        self.assertEqual(html.count('aria-sort="'), 4)
        self.assertIn('aria-sort="descending"><a href="', html)
        self.assertEqual(html.count('data-loading-link="#ticketTable"') >= 5, True)  # 4 headers + next page
        self.assertIn('<nav class="tv-pager" aria-label="Pagination">', html)  # visual refinement phase 3: component class
        self.assertRegex(html, r'aria-label="Next page" data-loading-link="#ticketTable"')
        self.assertIn('<label for="perPage">Rows per page</label>', html)
        tpl = open("templates/tickets/ticket_list.html", encoding="utf-8").read()
        self.assertNotIn("aria-sort", tpl)
        self.assertNotIn('class="pagination', tpl)
        self.assertIn('{% include "components/table_foot.html" with noun="ticket" target="#ticketTable" %}', tpl)

    def test_incident_list_uses_the_shared_components(self):
        tpl = open("templates/incidents/incident_list.html", encoding="utf-8").read()
        self.assertEqual(tpl.count('components/sort_th.html'), 4)
        self.assertNotIn("aria-sort", tpl)
        self.assertIn('{% include "components/table_foot.html" with noun="incident" target="#incidentTable" %}', tpl)
        html = self.page(self.manager, reverse("incidents:incident_list"))
        self.assertEqual(html.count("aria-sort"), 0)  # empty list: no table

    def test_pagination_component_target_is_optional(self):
        class Page:
            number, has_previous, has_next, start_index, end_index = 2, True, True, 21, 40

            def previous_page_number(self):
                return 1

            def next_page_number(self):
                return 3
        Page.paginator = type("P", (), {"num_pages": 3, "count": 60})()
        request = RequestFactory().get("/")
        plain = render_to_string("components/pagination.html", {"page_obj": Page(), "querystring": ""}, request)
        self.assertNotIn("data-loading-link", plain)
        dimmed = render_to_string("components/pagination.html", {"page_obj": Page(), "querystring": "", "target": "#x"}, request)
        # previous, next and (visual refinement phase 3) the page-number links 1 and 3 all dim the table
        self.assertEqual(dimmed.count('data-loading-link="#x"'), 4)
        self.assertIn('aria-label="Previous page" data-loading-link="#x"', dimmed)
        self.assertIn('aria-label="Next page" data-loading-link="#x"', dimmed)


class StackedRowLayoutTests(TestCase):
    def test_row_menu_stays_on_the_title_line_on_phones(self):
        """Group 1 made the row menu 40px wide; the stacked layout reserves 56px (40 + gap) so it stays beside the title."""
        css = open("static/css/app.css", encoding="utf-8").read()
        self.assertIn(".tv-table-stack td.tv-col-main { flex: 1 1 calc(100% - 56px);", css)
        self.assertIn(".tv-row-meta { display: flex;", css)
        self.assertIn(".tv-anchor { scroll-margin-top:", css)
        coarse = css[css.rindex("@media (pointer: coarse) {"):]
        self.assertIn(".tv-sla-chip { padding-block: 9px; margin-block: -9px; }", coarse)
